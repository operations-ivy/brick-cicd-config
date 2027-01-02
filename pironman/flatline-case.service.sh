#!/bin/bash
# Batocera's service for flatline-1's case: /userdata/system/services/flatline_case (install-flatline.sh).
# Batocera runs it with start at boot and stop at shutdown.
here=/userdata/system/flatline-case
pidfile=/var/run/flatline-case.pid

case "$1" in
    start)
        mkdir -p /var/run/flatline-case
        modprobe -a i2c_dev spidev
        # The loop brings it back if it ever fails.
        start-stop-daemon -S -b -q -m -p "$pidfile" --exec /bin/bash -- -c \
            "trap 'kill \$child; wait \$child; exit 0' TERM
             while true; do python3 $here/flatline_case.py >> /var/log/flatline-case.log 2>&1 & child=\$!; wait \$child; sleep 10; done"
        ;;
    stop)
        start-stop-daemon -K -q -p "$pidfile"
        rm -f "$pidfile"
        ;;
    restart)
        "$0" stop
        sleep 1
        "$0" start
        ;;
    status)
        if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then echo started; else echo stopped; fi
        ;;
esac
