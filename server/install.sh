#!/usr/bin/env bash
# Install or update the feeding server on the Pi. Run as your normal user:
#   bash server/install.sh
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
Environment=PET_DB=/var/lib/pet-tracking/pets.db PET_PORT=8080
ExecStart="$PWD/.venv/bin/python" app.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable pet-tracking
sudo systemctl restart pet-tracking

for _ in $(seq 20); do
  if .venv/bin/python -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8080/", timeout=2)' 2>/dev/null; then
    echo "Running: http://$(hostname).local:8080"
    exit 0
  fi
  sleep 1
done
echo "The server did not start. Logs:"
journalctl -u pet-tracking -n 30 --no-pager
exit 1
