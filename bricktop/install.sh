#!/bin/sh
# Install or update bricktop's host tooling. Run on bricktop from a copy of
# this directory (sudo, passwordless there). Safe to run again.
#
# - bricktop-hub: the NZXT hub's fan curve, the strip's colour, metrics for
#   node-exporter's textfile collector (bricktop_hub.py).
# - nct6775 at boot: the board's NCT6798D, so node-exporter reads the pump
#   and the CPU fan header (node_hwmon_fan_rpm).
# - qemu-user-binfmt: arm64 binaries run under QEMU (binfmt, with the
#   fix-binary flag, so inside containers too), for Jenkins' multi-arch image
#   builds (jenkins/lib/build.groovy).
set -eu
here=$(cd "$(dirname "$0")" && pwd)

sudo apt-get install -y -q liquidctl qemu-user-binfmt >/dev/null
grep -q '^flags: .*F' /proc/sys/fs/binfmt_misc/qemu-aarch64
echo nct6775 | sudo tee /etc/modules-load.d/nct6775.conf >/dev/null
sudo modprobe nct6775

sudo install -d /usr/local/lib/bricktop-hub /var/lib/node-exporter-textfile
sudo install -m 644 "$here/bricktop_hub.py" /usr/local/lib/bricktop-hub/
sudo install -m 644 "$here/bricktop-hub.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --quiet bricktop-hub
sudo systemctl restart bricktop-hub
sleep 3
systemctl is-active bricktop-hub
