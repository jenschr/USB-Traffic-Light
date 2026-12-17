#!/bin/sh
# Flash firmware/build/TrafficLight.ino.hex into the CH552 over USB.
#
# If the TrafficLight firmware is running, this first sends <boot> so the chip jumps to its
# bootloader. If it isn't (blank chip, broken or half-written firmware), the flasher waits
# 30 seconds: bridge JP1 on the bottom side and plug the board in during that time.
# vnproch55x is ch55xduino's flasher (x86_64, runs under Rosetta).
cd "$(dirname "$0")" || exit 1
hexFile=${1:-build/TrafficLight.ino.hex}
bootloaderWaitSeconds=30

if ./tl.py boot 2>/dev/null; then
    sleep 1
else
    echo "No TrafficLight serial port: waiting ${bootloaderWaitSeconds} s for the bootloader."
    echo "Bridge JP1 and plug the board in now (or it is already in the bootloader)."
fi

exec ./tools/vnproch55x -r "$bootloaderWaitSeconds" -t CH552 -c 3 "$hexFile"
