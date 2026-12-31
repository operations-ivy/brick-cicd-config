#!/bin/sh
# Teach this host the rescue stick, and enrol one. Run there as root from a
# copy of this directory; safe to run again:
#   install.sh <stick name> <stick serial> < public-key.pem
# Take a lost stick off with: rm /etc/necromancer/sticks/<stick name>.pem
set -eu
name=${1:-} serial=${2:-}
case $name in '' | *[!a-z0-9-]*) sed -n '2,6p' "$0" >&2; exit 2 ;; esac
case $serial in '' | *[!0-9A-F:]*) sed -n '2,6p' "$0" >&2; exit 2 ;; esac
[ "$(id -u)" = 0 ] || { echo "install.sh: run as root" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
key=$(mktemp)
trap 'rm -f "$key"' EXIT
cat >"$key"
openssl pkey -pubin -in "$key" -noout || { echo "install.sh: no public key on stdin" >&2; exit 1; }
install -d /usr/local/lib/necromancer /etc/necromancer
install -d -m 700 /etc/necromancer/sticks
install -m 644 "$here/necromancer.py" /usr/local/lib/necromancer/
install -m 644 "$here/necromancer@.service" /etc/systemd/system/
install -m 600 "$key" "/etc/necromancer/sticks/$name.pem"
sed "s/@SERIAL@/$serial/" "$here/99-necromancer.rules" >/etc/udev/rules.d/99-necromancer.rules
systemctl daemon-reload
udevadm control --reload
echo "$(hostname): the rescue stick $name is enrolled"
