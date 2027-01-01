#!/bin/sh
# Install or update the Pironman-cased nodes' host tooling (sprawl-worker-1,
# sprawl-worker-2, sprawl-worker-4). Run on the node from a copy of this directory (sudo,
# passwordless there), after SunFounder's pironman5. Safe to run again.
#
# - brick-neon-leds: the case LEDs in the theme's accents, in step on every
#   node (brick_neon_leds.py); pironman5's own LED driver is idled.
# - brick-sea: an ocean across the three OLEDs, its waves the cluster's
#   health (brick_sea.py); pironman5's OLED pages are turned off. Not on a
#   pironman5 older than its OLED addon (1.1.x, brick2000 on 2026-12-12):
#   with its OLED off it still blanks the screen every second.
# - pironman5 quiet: no --debug-level on its unit, and its InfluxDB without
#   the HTTP and continuous-query logs, at level warn (otherwise ~10,000
#   journal lines an hour, 2026-12-06).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
venv=/opt/pironman5/venv/bin/python3
[ -x "$venv" ] || { echo "install.sh: pironman5 isn't installed (no $venv)" >&2; exit 1; }

# pironman5's config.json is in /opt/pironman5 or inside its package, by version.
config=$(ls /opt/pironman5/config.json /opt/pironman5/venv/lib/python3*/site-packages/pironman5/config.json 2>/dev/null | head -1)
[ -n "$config" ] || { echo "install.sh: no pironman5 config.json" >&2; exit 1; }
restart=
[ "$(sudo "$venv" "$here/brick_neon_leds.py" --idle-pironman5 "$config")" = changed ] && restart=1

# The OLED: only a pironman5 whose disabled OLED stays quiet (pm_auto/addons/oled).
sea=
if ls -d /opt/pironman5/venv/lib/python3*/site-packages/pm_auto/addons/oled >/dev/null 2>&1; then
    sea=1
    [ "$(sudo "$venv" "$here/brick_sea.py" --disable-pironman5-oled "$config")" = changed ] && restart=1
else
    echo "install.sh: pironman5 here is too old for brick-sea (no pm_auto/addons/oled); the OLED stays pironman5's" >&2
fi

unit=/etc/systemd/system/pironman5.service
if grep -q -- '--debug-level' "$unit"; then
    sudo sed -i 's/ --debug-level=[a-z]*//' "$unit"
    restart=1
fi
influx=/etc/influxdb/influxdb.conf
if [ -f "$influx" ] && sudo grep -q -E '^\s*# (log-enabled = true|level = "info")$|^level = "error"$' "$influx"; then
    sudo sed -i -E 's/^\s*# log-enabled = true$/log-enabled = false/; s/^\s*# level = "info"$|^level = "error"$/level = "warn"/' "$influx"
    sudo systemctl restart influxdb
    restart=1
fi

sudo install -d /usr/local/lib/brick-neon-leds
# brick_sea.py goes in either way: the LEDs read the sea through it (calm without it).
sudo install -m 644 "$here/brick_neon_leds.py" "$here/brick_sea.py" /usr/local/lib/brick-neon-leds/
sudo install -m 644 "$here/brick-neon-leds.service" /etc/systemd/system/
[ -n "$sea" ] && sudo install -m 644 "$here/brick-sea.service" /etc/systemd/system/
sudo systemctl daemon-reload
[ -n "$restart" ] && sudo systemctl restart pironman5
# reenable: moves an older install's multi-user.target link to pironman5's.
sudo systemctl reenable --quiet brick-neon-leds
sudo systemctl restart brick-neon-leds
if [ -n "$sea" ]; then
    sudo systemctl reenable --quiet brick-sea
    sudo systemctl restart brick-sea
fi
sleep 3
systemctl is-active pironman5 brick-neon-leds ${sea:+brick-sea}
