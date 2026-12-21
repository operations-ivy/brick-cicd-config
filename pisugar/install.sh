#!/bin/sh
# Battery metrics for any Pi with a PiSugar (README, "PiSugar batteries").
# Run on the Pi, as root, from a copy of this folder:
#
#   sudo sh install.sh <host> [writer]
#
# <host> becomes the metrics' instance label (torgo, brick69, ...). [writer]
# is a user whose own programs write textfiles too (torgo-face's state): it
# joins the node-textfile group. pisugar-server must already be installed.
#
# - node-exporter on 127.0.0.1:9100 only (nothing on a strange network can
#   reach it), its textfile directory on tmpfs (/run: no SD card wear).
# - pisugar-metrics: the battery's level, voltage, charging and plugged-in
#   state, the safe-shutdown level and the RTC's offset, every 30 s.
# - vmagent: scrapes both and remote-writes to the cluster's Prometheus,
#   queued on disk while the Pi is away from Wi-Fi.
#
# Safe to rerun: it restarts a service only when its files changed.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
host=${1:?usage: sudo sh install.sh <host> [writer]}
writer=${2:-}
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

if ! dpkg -s prometheus-node-exporter victoria-metrics >/dev/null 2>&1; then
    apt-get install -y -q --no-install-recommends prometheus-node-exporter victoria-metrics python3
fi
# The package's own service is a whole time-series database: never wanted.
systemctl disable --now victoria-metrics.service 2>/dev/null || true
systemctl mask victoria-metrics.service >/dev/null

# The textfile directory, writable by the node-textfile group.
getent group node-textfile >/dev/null || groupadd --system node-textfile
if [ -n "$writer" ]; then
    usermod -aG node-textfile "$writer"
fi
echo 'd /run/node-exporter-textfile 2775 root node-textfile -' > /etc/tmpfiles.d/node-exporter-textfile.conf
systemd-tmpfiles --create /etc/tmpfiles.d/node-exporter-textfile.conf

node_args='ARGS="--web.listen-address=127.0.0.1:9100 --collector.textfile.directory=/run/node-exporter-textfile --collector.systemd --collector.systemd.unit-include=.+[.](service|timer)"'
if [ "$(cat /etc/default/prometheus-node-exporter 2>/dev/null)" != "$node_args" ]; then
    printf '%s\n' "$node_args" > /etc/default/prometheus-node-exporter
    systemctl restart prometheus-node-exporter.service
fi
systemctl enable --now prometheus-node-exporter.service

changed=no
install -d -m 755 /usr/local/lib/pisugar-metrics /etc/vmagent
if ! cmp -s "$here/pisugar_metrics.py" /usr/local/lib/pisugar-metrics/pisugar_metrics.py; then
    install -m 644 "$here/pisugar_metrics.py" /usr/local/lib/pisugar-metrics/pisugar_metrics.py
    changed=yes
fi
for unit in pisugar-metrics.service vmagent.service; do
    if ! cmp -s "$here/$unit" "/etc/systemd/system/$unit"; then
        install -m 644 "$here/$unit" "/etc/systemd/system/$unit"
        changed=yes
    fi
done
sed "s/INSTANCE/$host/g" "$here/agent.yml" > /etc/vmagent/agent.yml.new
if cmp -s /etc/vmagent/agent.yml.new /etc/vmagent/agent.yml; then
    rm /etc/vmagent/agent.yml.new
else
    mv /etc/vmagent/agent.yml.new /etc/vmagent/agent.yml
    changed=yes
fi

systemctl daemon-reload
systemctl enable pisugar-metrics.service vmagent.service >/dev/null 2>&1
if [ "$changed" = yes ]; then
    systemctl restart pisugar-metrics.service vmagent.service
else
    systemctl start pisugar-metrics.service vmagent.service
fi
echo "pisugar metrics: node-exporter, pisugar-metrics and vmagent running as $host"
