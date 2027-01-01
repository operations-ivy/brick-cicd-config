#!/bin/sh
# Install or update kernel message forwarding on a k3s node (README, "The
# nodes' kernel messages"). Run on the node from a copy of this directory
# (sudo, passwordless there). Safe to run again.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
sudo install -d /usr/local/lib/netconsole
sudo install -m 644 "$here/netconsole.py" /usr/local/lib/netconsole/
sudo install -m 644 "$here/netconsole-sender.service" /etc/systemd/system/
units=netconsole-sender
if python3 -I "$here/netconsole.py" receives; then
    sudo install -m 644 "$here/netconsole-receiver.service" /etc/systemd/system/
    units="netconsole-receiver $units"
fi
sudo systemctl daemon-reload
for unit in $units; do
    sudo systemctl enable --quiet "$unit"
    sudo systemctl restart "$unit"
done
systemctl is-active $units
