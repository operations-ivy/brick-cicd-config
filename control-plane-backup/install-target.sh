#!/bin/sh
# Make bricktop the control-plane backup's offsite copy. Run on bricktop from
# a copy of this directory (sudo, passwordless there), with the public key
# install.sh printed. Safe to run again.
#
# The key may only write new files into the backup dir (rrsync -wo
# -no-overwrite): it can't read, list, overwrite or delete them, or run
# anything else. brick-cp-backup-prune keeps the newest 30.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
key=${1:?usage: install-target.sh "ssh-ed25519 AAAA... brick-cp-backup@host"}
dir=/srv/ssd1/backups/k3s-control-plane

sudo install -d -o "$(id -un)" -g "$(id -gn)" -m 700 "$dir"
line="command=\"rrsync -wo -no-overwrite $dir\",restrict $key"
touch ~/.ssh/authorized_keys
grep -qxF "$line" ~/.ssh/authorized_keys || echo "$line" >> ~/.ssh/authorized_keys
sudo install -m 644 "$here/brick-cp-backup-prune.service" "$here/brick-cp-backup-prune.timer" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --quiet --now brick-cp-backup-prune.timer
systemctl is-active brick-cp-backup-prune.timer
