#!/usr/bin/env bash
# Install or update the feeding server on the Pi. Run as your normal user:
#   bash server/install.sh
# nginx serves the dashboard and the cameras on port 80 (nginx.conf).
# go2rtc relays the cameras' video, and restarts by itself when a camera is added on the web page (video.py).
# It also installs the Bluetooth listener for temperature sensors and outlets and turns Bluetooth on.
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
# Read-only: sensors.py never connects to a device or sends it a command. The + line turns Bluetooth on, which needs root.
sudo tee /etc/systemd/system/pet-tracking-sensors.service >/dev/null <<UNIT
[Unit]
Description=Pet sensor listener (Bluetooth, read-only)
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

GO2RTC_VERSION=1.11.0
GO2RTC_SHA256=876cb62cd9140e8bb21db02b4539d44aed5b565bc24996cb94f8b9e87ea035f0
if ! echo "$GO2RTC_SHA256  /usr/local/bin/go2rtc" | sha256sum --check --status 2>/dev/null; then
  [ "$(uname -m)" = aarch64 ] || { echo "Camera video needs 64-bit Raspberry Pi OS."; exit 1; }
  new=$(mktemp)
  curl -fsSL -o "$new" "https://github.com/AlexxIT/go2rtc/releases/download/v$GO2RTC_VERSION/go2rtc_linux_arm64"
  echo "$GO2RTC_SHA256  $new" | sha256sum --check --quiet
  sudo install -m 755 "$new" /usr/local/bin/go2rtc
  rm -f "$new"
fi
# The camera logins are in cameras.json. systemd hands go2rtc a copy, since it runs as a user with no access.
sudo tee /etc/systemd/system/pet-tracking-video.service >/dev/null <<UNIT
[Unit]
Description=Pet Tracking camera relay (go2rtc)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
DynamicUser=yes
LoadCredential=go2rtc.yaml:$PWD/go2rtc.yaml
LoadCredential=cameras.json:/var/lib/pet-tracking/video/cameras.json
ExecStart=/usr/local/bin/go2rtc -config %d/go2rtc.yaml -config %d/cameras.json
Restart=on-failure
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes

[Install]
WantedBy=multi-user.target
UNIT
sudo tee /etc/systemd/system/pet-tracking-video-reload.service >/dev/null <<UNIT
[Unit]
Description=Restart the camera relay after a camera is added or changed
StartLimitIntervalSec=0

[Service]
Type=oneshot
ExecStart=/usr/bin/systemctl restart pet-tracking-video.service
UNIT
sudo tee /etc/systemd/system/pet-tracking-video-reload.path >/dev/null <<UNIT
[Unit]
Description=Watch the list of cameras

[Path]
PathChanged=/var/lib/pet-tracking/video/cameras.json

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable pet-tracking pet-tracking-sensors pet-tracking-video pet-tracking-video-reload.path
sudo systemctl restart pet-tracking
cameras=/var/lib/pet-tracking/video/cameras.json
[ -e "$cameras" ] || (umask 077; mkdir -p "${cameras%/*}"; echo '{"streams": {}}' > "$cameras")
sudo systemctl restart pet-tracking-video-reload.path pet-tracking-video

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
