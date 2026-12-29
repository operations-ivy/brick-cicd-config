#!/bin/sh
# Install or update the nightly control-plane backup on the control plane
# (sprawl-control-1). Run there from a copy of this directory (sudo,
# passwordless there). Safe to run again. Prints the root SSH key's public
# half, for install-target.sh on bricktop.
set -eu
here=$(cd "$(dirname "$0")" && pwd)

sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q age >/dev/null
sudo install -d /usr/local/lib/brick-cp-backup /var/lib/node-exporter-textfile
sudo install -d -m 700 /etc/brick-cp-backup /var/backups/brick-cp
sudo install -m 644 "$here/brick_cp_backup.py" /usr/local/lib/brick-cp-backup/
sudo install -m 644 "$here/recipients.txt" /etc/brick-cp-backup/
sudo install -m 644 "$here/brick-cp-backup.service" "$here/brick-cp-backup.timer" /etc/systemd/system/
sudo test -f /root/.ssh/brick-cp-backup ||
    sudo ssh-keygen -q -t ed25519 -N '' -C "brick-cp-backup@$(hostname)" -f /root/.ssh/brick-cp-backup
sudo systemctl daemon-reload
sudo systemctl enable --quiet --now brick-cp-backup.timer
systemctl is-active brick-cp-backup.timer
sudo cat /root/.ssh/brick-cp-backup.pub
