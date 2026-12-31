#!/bin/sh
# Install or update Teleport on this host. Run there as root from a copy of
# this directory; safe to run again. Never touches sshd.
#   install.sh server            sprawl-worker-3 (keys in /etc/teleport-cert first)
#   install.sh agent [< token]   any other host; the join token on stdin, first time only
set -eu
role=${1:-}
case $role in server | agent) ;; *) sed -n '2,6p' "$0" >&2; exit 2 ;; esac
[ "$(id -u)" = 0 ] || { echo "install.sh: run as root" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
version=$(cat "$here/VERSION")
. /etc/os-release
export DEBIAN_FRONTEND=noninteractive

install -d -m 755 /etc/apt/keyrings
curl -fsS https://apt.releases.teleport.dev/gpg -o /etc/apt/keyrings/teleport.asc
echo "deb [signed-by=/etc/apt/keyrings/teleport.asc] https://apt.releases.teleport.dev/debian $VERSION_CODENAME stable/v${version%%.*}" \
    >/etc/apt/sources.list.d/teleport.list
apt-get update -q >/dev/null
apt-mark unhold teleport >/dev/null 2>&1 || true
apt-get install -y -q "teleport=$version" >/dev/null
apt-mark hold teleport >/dev/null  # upgrades are deliberate: bump VERSION

install -m 755 "$here/brick-ssh-open" /usr/local/sbin/brick-ssh-open
# Agents find the proxy without the router's DNS.
if [ "$role" = agent ] && ! grep -q ' teleport.brick.nozdormu.cloud' /etc/hosts; then
    echo '192.168.1.165 teleport.brick.nozdormu.cloud' >>/etc/hosts
fi
install -d -m 700 /var/lib/teleport
if [ "$role" = server ]; then
    # Upstream's lego: Debian's is built without the Porkbun provider.
    lego_version=v4.35.2
    if ! /usr/local/bin/lego --version 2>/dev/null | grep -qF "${lego_version#v}"; then
        scratch=$(mktemp -d)
        curl -fsSL "https://github.com/go-acme/lego/releases/download/$lego_version/lego_${lego_version}_linux_amd64.tar.gz" -o "$scratch/lego.tar.gz"
        echo "ee5be4bf457de8e3efa86a51651c75c87f0ee0e4e9f3ae14f6034d68365770f3  $scratch/lego.tar.gz" | sha256sum -c --quiet
        tar -xzf "$scratch/lego.tar.gz" -C "$scratch" lego
        install -m 755 "$scratch/lego" /usr/local/bin/lego
        rm -rf "$scratch"
    fi
    install -m 755 "$here/teleport-cert" /usr/local/sbin/teleport-cert
    install -m 644 "$here/teleport-cert.service" "$here/teleport-cert.timer" /etc/systemd/system/
    systemctl daemon-reload
    [ -s /etc/teleport-tls/teleport.crt ] || systemctl start teleport-cert.service
    systemctl enable --quiet --now teleport-cert.timer
    apt-get install -y -q age >/dev/null
    install -d /usr/local/lib/teleport-backup /etc/teleport-backup
    install -d -m 700 /srv/ssd1/backups/teleport
    install -m 644 "$here/teleport_backup.py" /usr/local/lib/teleport-backup/
    install -m 644 "$here/recipients.txt" /etc/teleport-backup/
    install -m 644 "$here/teleport-backup.service" "$here/teleport-backup.timer" /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --quiet --now teleport-backup.timer
elif [ ! -d /var/lib/teleport/proc ]; then
    (umask 077; cat >/var/lib/teleport/join-token)
    [ -s /var/lib/teleport/join-token ] || { echo "install.sh: no join token on stdin" >&2; exit 1; }
fi
sed "s/@NODENAME@/$(hostname)/g" "$here/$role.yaml" >/etc/teleport.yaml.new
chmod 600 /etc/teleport.yaml.new
teleport configure --test /etc/teleport.yaml.new >/dev/null
mv /etc/teleport.yaml.new /etc/teleport.yaml
systemctl enable --quiet teleport.service
systemctl restart teleport.service
for _ in $(seq 1 45); do
    if curl -fsS -m 3 http://127.0.0.1:3000/readyz >/dev/null 2>&1; then
        rm -f /var/lib/teleport/join-token
        [ "$role" = agent ] || tctl create -f "$here/backup-user.yaml" >/dev/null
        echo "$(hostname): teleport $version ($role) is ready"
        exit 0
    fi
    sleep 2
done
echo "$(hostname): teleport isn't ready; journalctl -u teleport" >&2
exit 1
