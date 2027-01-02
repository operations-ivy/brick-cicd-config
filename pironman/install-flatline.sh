#!/bin/sh
# Install or update flatline-1's case program (flatline_case.py), from this laptop: sh install-flatline.sh [host]
# flatline-1 runs Batocera (root over ssh, everything of ours under /userdata). Safe to run again. The first
# time it turns on the case's I2C (the OLED) and SPI (the LEDs) in config.txt, which waits for a restart.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
host=${1:-flatline-1}
tar -C "$here" -czf - flatline_case.py brick_sea.py brick_neon_leds.py TerminusTTF-Bold.ttf \
    flatline-case.service.sh flatline-case-game.sh |
ssh "$host" '
    set -eu
    dir=/userdata/system/flatline-case
    mkdir -p $dir /userdata/system/services /userdata/system/scripts
    tar -C $dir --no-same-owner -xzf -
    mv $dir/flatline-case.service.sh /userdata/system/services/flatline_case
    mv $dir/flatline-case-game.sh /userdata/system/scripts/flatline-case-game.sh
    chmod 755 /userdata/system/services/flatline_case /userdata/system/scripts/flatline-case-game.sh
    if ! grep -q "^dtparam=i2c_arm_baudrate=400000" /boot/config.txt; then
        mount -o remount,rw /boot
        cp /boot/config.txt /boot/config.txt.before-flatline-case
        sed -i -E "/^#?dtparam=(i2c_arm|spi)=/d" /boot/config.txt
        printf "\n[all]\n# flatline-case: the case OLED (I2C, fast) and LEDs (SPI)\ndtparam=i2c_arm=on\ndtparam=i2c_arm_baudrate=400000\ndtparam=spi=on\n" >> /boot/config.txt
        mount -o remount,ro /boot
        echo "restart needed: I2C and SPI turned on in config.txt"
    fi
    batocera-services enable flatline_case
    if [ -e /dev/i2c-1 ] && [ -e /dev/spidev0.0 ]; then
        /userdata/system/services/flatline_case restart
        sleep 3
        /userdata/system/services/flatline_case status
    fi'
