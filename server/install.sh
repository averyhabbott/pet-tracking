#!/usr/bin/env bash
# Install or update the feeding server on the Pi. Run as your normal user:
#   bash server/install.sh
# nginx serves the dashboard and the cameras on port 80 (nginx.conf).
# It also installs the Bluetooth listener for temperature sensors and turns Bluetooth on.
# It also sets up PlatformIO, which builds the tag firmware and flashes tags plugged in by USB. The first
# time, that downloads the compiler and takes a while.
# The database lives in /var/lib/pet-tracking and is kept across updates.
set -euo pipefail
[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, not with sudo."; exit 1; }
cd "$(dirname "$(readlink -f "$0")")"

python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10 or newer is needed"'
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install -q -r requirements.txt

sudo tee /etc/systemd/system/pet-tracking.service >/dev/null <<UNIT
[Unit]
Description=Pet feeding server
After=network.target

[Service]
User=$(id -un)
WorkingDirectory=$PWD
StateDirectory=pet-tracking
SupplementaryGroups=dialout
Environment=PET_DB=/var/lib/pet-tracking/pets.db PET_PORT=8081
ExecStart="$PWD/.venv/bin/python" app.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
# Receive only: sensors.py never transmits. The + line turns Bluetooth on, which needs root.
sudo tee /etc/systemd/system/pet-tracking-sensors.service >/dev/null <<UNIT
[Unit]
Description=Pet sensor listener (Bluetooth, receive only)
After=bluetooth.service pet-tracking.service
StartLimitIntervalSec=0

[Service]
User=$(id -un)
WorkingDirectory=$PWD
Environment=PET_DB=/var/lib/pet-tracking/pets.db
ExecStartPre=+/bin/sh -c 'for r in /sys/class/rfkill/*; do if [ "\$\$(cat \$\$r/type)" = bluetooth ]; then echo 0 > \$\$r/soft; fi; done; sleep 2'
ExecStart="$PWD/.venv/bin/python" sensors.py
AmbientCapabilities=CAP_NET_RAW CAP_NET_ADMIN
CapabilityBoundingSet=CAP_NET_RAW CAP_NET_ADMIN
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable pet-tracking pet-tracking-sensors
sudo systemctl restart pet-tracking

[ -x /usr/sbin/nginx ] || { sudo apt-get update -q; sudo apt-get install -y -q nginx; }
sudo install -m 644 nginx.conf /etc/nginx/sites-available/pet-tracking
sudo ln -sf ../sites-available/pet-tracking /etc/nginx/sites-enabled/pet-tracking
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl enable nginx
sudo systemctl restart nginx

for _ in $(seq 20); do
  if .venv/bin/python -c 'import urllib.request as u; u.urlopen("http://127.0.0.1/", timeout=2)' 2>/dev/null; then
    sudo systemctl restart pet-tracking-sensors
    echo "The dashboard is up. Building the tag firmware..."
    [ -x ../tag/.venv/bin/python ] || python3 -m venv ../tag/.venv
    ../tag/.venv/bin/python -m pip install -q "platformio>=6.2,<7"
    ../tag/.venv/bin/pio run -s -d ../tag
    echo "Running: http://$(hostname).local"
    exit 0
  fi
  sleep 1
done
echo "The server did not start. Logs:"
journalctl -u pet-tracking -u nginx -n 30 --no-pager
exit 1
