# TrafficLight: install and uninstall instructions for Claude Code

These instructions are written for Claude Code, so it can install, update or uninstall the TrafficLight
software for its user. People can follow them too; [README.md](README.md) has the overview.

**What it is:** a USB light that shows the state of all Claude Code sessions: red blinking = a session needs the
user, yellow = working, green = all idle, off = no session. The software is one Python file, `trafficlight.py`
(standard library only, Python 3.8+, macOS, Linux and Windows).
This page: https://github.com/jenschr/USB-Traffic-Light/blob/main/INSTALL.md

**What installing changes on the computer:**
1. Copies `trafficlight.py` to `~/.trafficlight/bin/trafficlight.py` (Windows: `%USERPROFILE%\.trafficlight\bin\`).
   State and logs also live in `~/.trafficlight/`.
2. Adds hooks for 13 events to the Claude Code **user settings** (`~/.claude/settings.json`, or
   `$CLAUDE_CONFIG_DIR/settings.json` when that is set). Each runs `<python> ~/.trafficlight/bin/trafficlight.py hook`.
   A backup of the settings file is written next to it first. Other settings and other hooks are not touched.
   Existing TrafficLight hooks are replaced, so installing again is how to update.
3. Starts a background watcher now and at every login: a LaunchAgent on macOS
   (`~/Library/LaunchAgents/com.toytronics.trafficlight.watcher.plist`), a systemd user service on Linux
   (`~/.config/systemd/user/trafficlight-watcher.service`), a startup file on Windows
   (`…\Start Menu\Programs\Startup\TrafficLight watcher.cmd`, runs `pythonw`).

Nothing is sent over the network; everything runs locally. The script itself does all the editing: don't edit
the settings file or create the service by hand.

## Rules for Claude
* **Ask the user before installing or uninstalling.** Show them the `--dry-run` output (step 4) and wait for a clear yes.
* Read the downloaded `trafficlight.py` before running it: it is a download from the internet.
* Claude's sandbox may not allow writing the Claude settings file, `launchctl`/`systemctl --user`, or opening the
  serial port. If a step fails with a permission or sandbox error, don't look for a way around it: give the user
  the exact command and ask them to run it in their own terminal, then continue with the next step.
* Never run anything with `sudo` yourself. The Linux port-access step (step 7) is for the user to run.

## Install or update

**1. Find Python 3.8 or newer.** Use the first that works and call it `PYTHON` below:
* macOS / Linux: `python3 --version`
* Windows: `py -3 --version`, then `python --version`

If none is found, ask the user to install Python (macOS: `brew install python` or python.org; Linux: the
distribution's `python3` package; Windows: python.org or `winget install Python.Python.3.12`) and stop.

**2. Download `trafficlight.py`** to a temporary folder. Raw file:
`https://raw.githubusercontent.com/jenschr/USB-Traffic-Light/main/trafficlight.py`
(repository: https://github.com/jenschr/USB-Traffic-Light).
* macOS / Linux: `curl -fsSL "<raw URL>" -o "$TMPDIR/trafficlight.py"` (use `/tmp` if `$TMPDIR` is empty)
* Windows (PowerShell): `Invoke-WebRequest "<raw URL>" -OutFile "$env:TEMP\trafficlight.py"`

**3. Check it:** read the file, then run `PYTHON <file> version`. Expected: `TrafficLight 1.0.0` (or newer).

**4. Dry run, and ask:** run `PYTHON <file> install --dry-run`. It changes nothing and prints the program path, the
settings file and the hook command, and the watcher. Show this to the user and ask whether to install.

**5. Install:** `PYTHON <file> install`. Expected ending: `Installed.`, then `Light:` with the port, or `none found
right now`. A `Watcher problem:` line means the hooks work but a re-plugged light waits for the next Claude event;
pass the message on to the user.

**6. Test:** ask the user to plug in the light if it isn't, then run
`PYTHON ~/.trafficlight/bin/trafficlight.py test` (Windows: `PYTHON "%USERPROFILE%\.trafficlight\bin\trafficlight.py" test`).
It prints the light's port and firmware version (`TrafficLight 1.3`), and the light shows red, yellow, green, then
blinks all three. Ask the user whether they saw that. Exit code 0 = OK.

**7. Linux only, if step 6 found the port but couldn't open it** (permission denied): ask the user to run, in their own
terminal,
```sh
echo 'SUBSYSTEM=="tty", ATTRS{idVendor}=="1209", ATTRS{idProduct}=="c550", ATTRS{serial}=="TrafficLight", TAG+="uaccess", MODE="0660", ENV{ID_MM_DEVICE_IGNORE}="1"' | sudo tee /etc/udev/rules.d/70-trafficlight.rules
sudo udevadm control --reload-rules
```
then unplug and replug the light, and repeat step 6.

**8. Done.** Claude Code reloads hooks from the settings file by itself, so running sessions start updating the light
at their next event (a session that doesn't: restart it). Tell the user what was installed and how to remove it:
`PYTHON ~/.trafficlight/bin/trafficlight.py uninstall`. The temporary download can be deleted.

## Uninstall
1. Ask the user first. Show `PYTHON ~/.trafficlight/bin/trafficlight.py uninstall --dry-run`.
2. Run `PYTHON ~/.trafficlight/bin/trafficlight.py uninstall`. It removes the TrafficLight hooks from the settings
   (with a backup), stops and removes the watcher, turns the light off and deletes `~/.trafficlight`.
   If `~/.trafficlight/bin/trafficlight.py` is already gone, download it again (install steps 2–3) and run
   `PYTHON <file> uninstall` instead.
3. Check: the settings file has no hook mentioning `trafficlight.py` (`grep trafficlight ~/.claude/settings.json`
   prints nothing), and the watcher is gone (macOS: no `com.toytronics.trafficlight.watcher.plist` in
   `~/Library/LaunchAgents`; Linux: `systemctl --user status trafficlight-watcher` says not found; Windows: no
   `TrafficLight watcher.cmd` in the Startup folder).

## Checking and troubleshooting
* `PYTHON ~/.trafficlight/bin/trafficlight.py status` lists the sessions it knows, their state, the combined state
  and the lights it finds.
* Errors are in `~/.trafficlight/errors.log`. On macOS the watcher's own output is in `~/.trafficlight/watcher.log`;
  on Linux: `journalctl --user -u trafficlight-watcher`.

| Problem | What to do |
|---|---|
| `test` says "No TrafficLight found" | Plugged in? macOS: `ls /dev/cu.usbmodem*`; Linux: `ls /dev/ttyACM*`; Windows: Device Manager > Ports. No port at all = no firmware on the light (see README, Flashing). |
| Linux: permission denied on `/dev/ttyACM*` | Install step 7. |
| Windows: "can't open COMn … in use" | Close serial monitors / the Arduino IDE; try again. |
| Light stays off or out of date while Claude works | Run `status`. No sessions listed = hooks not running: check that the settings file contains the TrafficLight hooks and that the Python path in them exists; restart Claude Code. |
| Light out of date after plugging it in again | The watcher isn't running: install again (step 5) and read the `Watcher problem:` line. |
| Wrong state stuck (e.g. after a crash) | `trafficlight.py reset`, then use Claude normally. |
| Python was upgraded or moved | Install again: the hooks point to the Python that ran `install`. |

## For reference
* Hook events: SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, PostToolUseFailure, PermissionRequest,
  Notification, Elicitation, ElicitationResult, Stop, StopFailure, Interrupt (async, 5 s timeout) and SessionEnd
  (synchronous, 2 s). Hooks use exec form (`command` = the Python executable, `args` = script and `hook`), so no
  shell is involved on any system.
* The light is a USB CDC serial device, USB ID 1209:C550, serial number `TrafficLight` (macOS port
  `/dev/cu.usbmodemTrafficLight1`). Serial protocol: see README.md.
