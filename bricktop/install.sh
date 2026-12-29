#!/bin/sh
# Install or update bricktop's host tooling. Run on bricktop from a copy of
# this directory (sudo, passwordless there). Safe to run again.
#
# - bricktop-hub: the NZXT hub's fan curve, the strip (the Pironman nodes' neon
#   show while the board is ok, brick_neon_leds.py), metrics for
#   node-exporter's textfile collector (bricktop_hub.py).
# - nct6775 at boot: the board's NCT6798D, so node-exporter reads the pump
#   and the CPU fan header (node_hwmon_fan_rpm).
# - qemu-user-binfmt: arm64 binaries run under QEMU (binfmt, with the
#   fix-binary flag, so inside containers too), for Jenkins' multi-arch image
#   builds (jenkins/lib/build.groovy).
# - bricktop-cpu-cap: every core capped at 4.7 GHz, the stock all-core
#   turbo, at boot and before k3s; the BIOS overclock to 5.1 GHz is unstable.
# - bricktop-lan-name: bricktop.local goes on answering once the host is
#   sprawl-worker-3 (homelab#30).
set -eu
here=$(cd "$(dirname "$0")" && pwd)

sudo apt-get install -y -q avahi-utils liquidctl qemu-user-binfmt >/dev/null
grep -q '^flags: .*F' /proc/sys/fs/binfmt_misc/qemu-aarch64
echo nct6775 | sudo tee /etc/modules-load.d/nct6775.conf >/dev/null
sudo modprobe nct6775

sudo install -d /usr/local/lib/bricktop-hub /var/lib/node-exporter-textfile
sudo install -m 644 "$here/bricktop_hub.py" "$here/brick_neon_leds.py" "$here/bricktop-lan-name" \
    /usr/local/lib/bricktop-hub/
sudo install -m 644 "$here/bricktop-hub.service" "$here/bricktop-cpu-cap.service" \
    "$here/bricktop-lan-name.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --quiet --now bricktop-cpu-cap
sudo systemctl restart bricktop-cpu-cap
[ "$(sort -u /sys/devices/system/cpu/cpu*/cpufreq/scaling_max_freq)" = 4700000 ]
sudo systemctl enable --quiet bricktop-hub
sudo systemctl restart bricktop-hub
sudo systemctl enable --quiet bricktop-lan-name
sudo systemctl restart bricktop-lan-name
sleep 3
systemctl is-active bricktop-hub
