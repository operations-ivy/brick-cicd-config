#!/bin/bash
# Batocera calls this at a game's start and stop (/userdata/system/scripts): gameStart system emulator core rom.
mkdir -p /var/run/flatline-case
case "$1" in
    gameStart) printf '%s\n' "$5" > /var/run/flatline-case/game ;;
    gameStop) rm -f /var/run/flatline-case/game ;;
esac
