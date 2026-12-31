#!/bin/sh
# Give sprawl-worker-2 the account and folder Teleport's nightly backup lands
# in. Run there as root; safe to run again. The account has no password or key.
set -eu
folder=/srv/data/backups/teleport
mountpoint -q /srv/data || { echo "install-backup-target: /srv/data isn't mounted" >&2; exit 1; }
install -d -m 755 /srv/data/backups
id teleport-backup >/dev/null 2>&1 ||
    useradd --system --home-dir "$folder" --no-create-home --shell /bin/sh teleport-backup
install -d -o teleport-backup -g teleport-backup -m 700 "$folder"
echo "$(hostname): $folder is ready"
