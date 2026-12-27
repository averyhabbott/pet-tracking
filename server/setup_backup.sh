#!/usr/bin/env bash
# Set up nightly backups to a PRIVATE GitHub repo. Run as your normal user:
#   bash server/setup_backup.sh git@github.com:<owner>/<repo>.git
# The first run prints a key to add to the repo. Then run it again.
set -euo pipefail
[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, not with sudo."; exit 1; }
[[ "${1:-}" =~ ^git@github\.com:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\.git$ ]] || {
  echo "Usage: bash server/setup_backup.sh git@github.com:<owner>/<repo>.git"; exit 1; }
url=$1 name=${BASH_REMATCH[1]}
cd "$(dirname "$(readlink -f "$0")")"
state=/var/lib/pet-tracking repo=/var/lib/pet-tracking/backup
key=$HOME/.ssh/pet-tracking-backup hosts=$HOME/.ssh/pet-tracking-github-hosts

# A page anyone can open means the repo is public.
code=$(curl -s -o /dev/null -w '%{http_code}' "https://github.com/$name")
[ "$code" = 404 ] || { echo "GitHub answered $code for $name. It must be a private repo."; exit 1; }

[ -f "$key" ] || ssh-keygen -q -t ed25519 -N "" -C "$(hostname) backup" -f "$key"
# GitHub's own list of its server keys, fetched over HTTPS.
curl -fsS https://api.github.com/meta | python3 -c '
import json, sys
print(*("github.com " + k for k in json.load(sys.stdin)["ssh_keys"]), sep="\n")' >"$hosts"

[ -d "$repo/.git" ] || git init -q -b main "$repo"
git -C "$repo" config core.sshCommand \
  "ssh -i '$key' -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$hosts'"
git -C "$repo" remote remove origin 2>/dev/null || true
git -C "$repo" remote add origin "$url"

if ! git -C "$repo" ls-remote origin >/dev/null 2>&1; then
  echo "The Pi can't open $name yet. On GitHub, open that repo's Settings > Deploy keys > Add deploy key,"
  echo "tick 'Allow write access', and paste this line. Then run this again."
  echo
  cat "$key.pub"
  exit 1
fi

sudo tee /etc/systemd/system/pet-tracking-backup.service >/dev/null <<UNIT
[Unit]
Description=Back up the pet feeding database
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=$(id -un)
WorkingDirectory=$PWD
Environment=PET_DB=$state/pets.db PET_BACKUP_REPO=$repo
ExecStart="$PWD/.venv/bin/python" backup.py
Restart=on-failure
RestartSec=15min
UNIT
# Persistent: if the Pi was off at 3:30, the backup runs at the next start.
sudo tee /etc/systemd/system/pet-tracking-backup.timer >/dev/null <<UNIT
[Unit]
Description=Nightly pet feeding backup

[Timer]
OnCalendar=*-*-* 03:30
Persistent=true

[Install]
WantedBy=timers.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now pet-tracking-backup.timer
PET_DB=$state/pets.db PET_BACKUP_REPO=$repo .venv/bin/python backup.py
