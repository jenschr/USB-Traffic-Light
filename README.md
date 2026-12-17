# TrafficLight

A tiny USB-C light (CH552P microcontroller, red, yellow and green LED) that shows what your
[Claude Code](https://code.claude.com) sessions are doing, across every terminal, the desktop app and IDEs:

| Light | Meaning |
|---|---|
| red, blinking | at least one session needs you (permission prompt, question, input request) |
| yellow, solid | at least one session is working |
| green, solid | every open session is idle |
| off | no session is open |

Works with **Claude Code** (terminal, the Code tab of the Claude desktop app, VS Code and JetBrains extensions) on
**macOS, Linux and Windows**. Ordinary chats in the Claude app or on claude.ai have no hooks and don't change the light. Needs Python 3.8 or newer (standard library only, nothing to `pip install`).

## Install

**With Claude:** tell Claude Code: *Install the TrafficLight from https://github.com/jenschr/USB-Traffic-Light/blob/main/INSTALL.md*
It downloads one file, shows you what will change, and installs after you agree.

**By hand:** download [`trafficlight.py`](trafficlight.py) (or clone this repository), plug in the light, then

```sh
python3 trafficlight.py install --dry-run   # shows what will change, changes nothing
python3 trafficlight.py install
python3 ~/.trafficlight/bin/trafficlight.py test
```

On Windows use `py` instead of `python3`, and `%USERPROFILE%\.trafficlight\bin\trafficlight.py`.

Install copies `trafficlight.py` to `~/.trafficlight/bin/`, adds hooks for 13 events to your Claude Code user settings
(`~/.claude/settings.json`, or `$CLAUDE_CONFIG_DIR/settings.json`; a backup is made first, nothing else in it is
changed), and starts a small background watcher at login. Running it again updates an existing install.

**Uninstall:** `python3 ~/.trafficlight/bin/trafficlight.py uninstall` (add `--dry-run` to see what it removes first).
It removes the hooks, the watcher and `~/.trafficlight`, and turns the light off.

Other commands: `trafficlight.py status` (sessions, combined state, lights found), `trafficlight.py reset` (forget all
sessions, light off), `trafficlight.py version`.

### Linux: access to the serial port
The light is a USB serial port, `/dev/ttyACM0` or similar. If `trafficlight.py test` finds the light but can't open
it, allow your user to use it, then unplug and plug the light in again:

```sh
echo 'SUBSYSTEM=="tty", ATTRS{idVendor}=="1209", ATTRS{idProduct}=="c550", ATTRS{serial}=="TrafficLight", TAG+="uaccess", MODE="0660", ENV{ID_MM_DEVICE_IGNORE}="1"' | sudo tee /etc/udev/rules.d/70-trafficlight.rules
sudo udevadm control --reload-rules
```

The rule also tells ModemManager to leave the light alone (it would otherwise probe it with modem commands).
Alternative: `sudo usermod -aG dialout $USER` (Arch: `uucp`), then log out and in again.

## Testing the light with tl.py

`tl.py` sends one command to the light and prints its answer. It's the quickest way to check a light, try the colours
and modes, or set the brightness. It needs `trafficlight.py` next to it (it uses the same port finding), so run it
from a clone of this repository:

```sh
python3 tl.py id                 # -> <id> -> TrafficLight 1.3   (the firmware version)
python3 tl.py red                # red on (solid is the default mode)
python3 tl.py yellow blink
python3 tl.py green slowpulse
python3 tl.py all on             # all three on
python3 tl.py all off
```

On Windows: `py tl.py red blink`. On macOS and Linux `./tl.py red blink` works too.

**Commands:** `tl.py <colour> [mode]`

| colour | | mode | |
|---|---|---|---|
| `red` | | `solid` or `on` | on (the default) |
| `yellow` | | `blink` | 0.5 s on, 0.5 s off |
| `green` | | `pulse` | breathing, 1.2 s |
| `all` | all three LEDs | `slowpulse` | breathing, 3 s |
| | | `off` | off |

Every command first turns the other LEDs off, so `tl.py yellow` shows only yellow.

**Brightness:** each LED has a maximum brightness (0–255) that every mode scales to. It's saved on the light and
survives unplugging.

```sh
python3 tl.py bright                 # -> bright 255 255 60   (red, yellow, green)
python3 tl.py bright 255 255 60      # set red, yellow, green; turns all three on so you can compare them
```

The defaults are 255 / 255 / 60, because the green LED is much brighter than the other two. Tune by eye: run
`bright` with different values until all three look equally bright.

**Answers and exit code:** the light answers `ok`, or `err colour`, `err mode`, `err brightness: …`.
`tl.py` exits with 0 when the command worked and 1 when there was no answer or an error, so it can be used in scripts.

**Which port:** without `--port`, `tl.py` uses the one TrafficLight it finds: `/dev/cu.usbmodemTrafficLight1` on macOS,
the `/dev/ttyACM*` port whose USB serial number is "TrafficLight" on Linux, the matching COM port on Windows.
With two lights plugged in, pick one: `python3 tl.py --port /dev/cu.usbmodemTrafficLight3 red` (Windows:
`--port COM5`, Linux: `--port /dev/ttyACM1`).

**Together with Claude Code:** with the hooks installed, the light shows your sessions' state, and your test command
stays until that state changes (the next prompt, tool call or reply). To test with nothing interfering, quit Claude
Code first, or put the light back with `python3 ~/.trafficlight/bin/trafficlight.py reset` when you're done.
On Windows only one program can have the port open at a time: if `tl.py` says the port is in use, try again (a hook
was sending at that moment) or close serial monitors and the Arduino IDE.

**`tl.py boot`** restarts the light into its USB bootloader for a firmware update (see below). It stays dark and
doesn't answer until it's flashed or unplugged.

**No light found?**
* `trafficlight.py test` prints what to check for your system.
* macOS: `ls /dev/cu.usbmodem*` should list `/dev/cu.usbmodemTrafficLight1`.
* Linux: `ls /dev/ttyACM*`; see the access section above.
* Windows: Device Manager > Ports (COM & LPT) should show a "USB Serial Device (COMn)" when the light is plugged in.
* A light with no or broken firmware doesn't show up as a serial port at all: flash it (see below).

## How it works
* Claude Code runs `trafficlight.py hook` on each of 13 events (SessionStart, UserPromptSubmit, PreToolUse,
  PostToolUse, PostToolUseFailure, PermissionRequest, Notification, Elicitation, ElicitationResult, Stop,
  StopFailure, Interrupt, SessionEnd). The hooks run in the background (async) and never print anything or fail, so
  they can't slow down or change what Claude does. Errors go to `~/.trafficlight/errors.log`.
* Each session's state is a small JSON file in `~/.trafficlight/sessions/`, together with its Claude process id;
  sessions whose process is gone are dropped, so a crashed session can't leave the light yellow or red. The light
  shows the most urgent state over all sessions: red > yellow > green.
* A command goes to the light only when the state changes (repeating one would restart the blink), or when the light
  was plugged in again.
* The background watcher (`trafficlight.py watch`; a LaunchAgent on macOS, a systemd user service on Linux, a startup
  entry on Windows) checks once a second, so a light that is plugged in gets the current state right away.
* **Red turns yellow as soon as you approve a command** (macOS and Linux): no hook fires when you click Allow, only
  when the approved tool has finished. So the hook remembers the command, and the watcher switches to yellow when
  Claude starts a program running it. On Windows, and for other tools, red lasts until the approved tool finishes.
* Everything stays on your computer. The hooks see Claude Code's event data (session id, event and tool name, and
  for permission prompts the command); only a short piece of the command is stored, while the dialog is open.
* For debugging, create the file `~/.trafficlight/debug`: the watcher then logs what it sees during permission
  prompts to `errors.log`.

## Hardware and firmware

The board: CH552P in QFN-16, USB-C plug, three 1206 LEDs (anodes on VBUS, driven active low through resistors).
The firmware is an Arduino sketch for the [ch55xduino](https://github.com/DeqingSun/ch55xduino) core.

* `TrafficLight/TrafficLight.ino`: the sketch. Arduino IDE or arduino-cli with the ch55xduino core
  (board manager URL `https://raw.githubusercontent.com/DeqingSun/ch55xduino/ch55xduino/package_ch55xduino_mcs51_index.json`),
  board **CH552 Board**, USB Settings **USER CODE w/ 148B USB ram**, Clock **24 MHz (internal), 5V**, Bootloader pin
  **P3.6 (D+) pull-up**. ch55xduino compiles sketches as **C** with SDCC: no C++, no classes; `USBSerial_*` functions
  instead of `Serial.`.
* `TrafficLight/src/usbCdc/`: ch55xduino's USB serial code (from its CDCinUserCode example), copied into the sketch so
  the USB strings can be changed: product and serial number **TrafficLight**, manufacturer ToyTronics. USB ID stays
  1209:C550 (ch55xduino's pid.codes ID); the serial number is what tells a TrafficLight apart.
* `build/TrafficLight.ino.hex`: the latest build (v1.3: 10.0 kB of 14 kB flash, 265 B of 876 B xRAM).

### Flashing
* **macOS:** `./flash.sh`. It sends `<boot>` if the firmware is running, then flashes the hex with `tools/vnproch55x`
  (ch55xduino's flasher, an Intel binary: needs Rosetta on Apple silicon). With no working firmware (blank, broken or
  half-written) it waits 30 s: bridge the **JP1** jumper on the board and plug it in.
* **Linux and Windows:** open the sketch in the Arduino IDE with the settings above and click Upload; ch55xduino
  brings its own flasher for each system. If the light isn't running the firmware, bridge JP1 while plugging it in.
  Windows needs a WinUSB driver for the bootloader (USB 4348:55E0) the first time: install it with
  [Zadig](https://zadig.akeo.ie/). Linux needs access to that USB device (udev rule for `4348:55e0`, or run the
  upload once as root).
* Never unplug the light while it's being flashed. If it happens, use JP1 and flash again.

### Build without the IDE
`arduino-cli compile -b CH55xDuino:mcs51:ch552:usb_settings=user148,clock=24internal --output-dir build TrafficLight`

### Serial protocol (USB CDC, any baud rate except 1200)
* `<colour, mode>`: colour = `red` `yellow` `green` `all`; mode = `solid`/`on` (default), `blink` (0.5 s),
  `pulse` (1.2 s breath), `slowpulse` (3 s breath), `off`. Each command first turns all LEDs off.
* `<id>` answers `TrafficLight 1.3`. `<boot>` jumps to the bootloader.
* `<bright, 255, 255, 60>` sets the maximum brightness of red, yellow and green (0–255); every mode scales to it. It
  also turns all three on (solid) for comparing. Saved in the CH552's data flash (byte 0 = marker 0x5A, bytes 1–3 =
  red, yellow, green; only changed bytes are written). `<bright>` answers `bright 255 255 60`.
* Answers end in CR LF: `ok`, `err colour`, `err mode`, `err brightness: …`, `err too many words`.
* Case and spaces are ignored. Opening the port at 1200 baud and dropping DTR also enters the bootloader (the
  Arduino upload does that), so never use 1200 baud for normal commands.

### How the firmware drives the LEDs (all active low)
* Red P3.0 = PWM1, yellow P3.1 = PWM2 (alternate pins via `PIN_FUNC`), inverted polarity so `PWM_DATA` = brightness.
  ~980 Hz.
* Green P1.6: software PWM on Timer2 (Fsys/12, 2040-tick period ≈ 980 Hz). The interrupt fires twice per period, at
  each edge, and loads RCAP2 with the length of the segment after the next one. Segments are at least 20 µs.
* Breathing: a triangle squared (gamma 2) so the fade looks even. Power-on: red, yellow, green for 0.25 s each, then off.

## Repository layout
| | |
|---|---|
| `trafficlight.py` | the host program: hooks, watcher, install, uninstall, test (one file, copied to `~/.trafficlight/bin/`) |
| `INSTALL.md` | install and uninstall instructions written for Claude Code |
| `tl.py` | send single commands to the light |
| `TrafficLight/` | firmware sketch |
| `build/TrafficLight.ino.hex` | firmware build |
| `flash.sh`, `tools/vnproch55x` | flashing on macOS |
