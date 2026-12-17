#!/usr/bin/env python3
"""TrafficLight: shows the combined state of all Claude Code sessions on a USB TrafficLight.

    red, blinking       at least one session needs you (permission prompt, question, input request)
    yellow, solid       at least one session is working
    green, solid        every open session is idle
    off                 no session is open

One self-contained file, Python 3.8+ standard library only. macOS, Linux and Windows.

Setting up (see INSTALL.md):
    trafficlight.py install --dry-run    show what install would change, change nothing
    trafficlight.py install              copy this file to ~/.trafficlight/bin, add the Claude Code hooks
                                         to the user settings, start the background watcher
    trafficlight.py uninstall            remove all of that again (also turns the light off)

Using it:
    trafficlight.py test                 find the light, show its firmware version, cycle the colours
    trafficlight.py status               list the sessions, the combined state and the lights
    trafficlight.py reset                forget all sessions and turn the light off
    trafficlight.py version

Run by Claude Code and the system (not by people):
    trafficlight.py hook                 one hook event on stdin: record that session's state, update the light
    trafficlight.py watch                background watcher: a light that is plugged in gets the current state
                                         within a second; drops sessions whose Claude process is gone

State lives in ~/.trafficlight (one small JSON file per session). Errors go to ~/.trafficlight/errors.log and
never reach Claude: a missing light must not slow a session down.
"""
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import traceback

trafficLightVersion = "1.0.0"

isWindows = sys.platform == "win32"
isMac = sys.platform == "darwin"
isLinux = sys.platform.startswith("linux")

if isWindows:
    import ctypes
    import ctypes.wintypes
    import msvcrt
    import winreg
else:
    import fcntl
    import termios

stateDirectory = os.path.expanduser(os.environ.get("TRAFFICLIGHT_STATE_DIRECTORY", "~/.trafficlight"))
installDirectory = os.path.join(stateDirectory, "bin")
installedScriptPath = os.path.join(installDirectory, "trafficlight.py")
sessionDirectory = os.path.join(stateDirectory, "sessions")
lockFilePath = os.path.join(stateDirectory, "lock")
lastSentFilePath = os.path.join(stateDirectory, "last_sent.json")
watcherProcessIdFilePath = os.path.join(stateDirectory, "watcher.pid")
errorLogPath = os.path.join(stateDirectory, "errors.log")
debugFlagPath = os.path.join(stateDirectory, "debug")  # create this file to log what the watcher sees
maximumErrorLogBytes = 100_000

watchIntervalSeconds = 1
watchErrorPauseSeconds = 5
isDryRun = bool(os.environ.get("TRAFFICLIGHT_DRY_RUN"))  # print light commands instead of sending (testing)

idleState = "idle"
workingState = "working"
attentionState = "attention"

# Highest priority first: one session that needs you outranks any number of working ones.
statesByPriority = [attentionState, workingState, idleState]

lightCommandForState = {
    attentionState: "<red, blink>",
    workingState: "<yellow, solid>",
    idleState: "<green, solid>",
    None: "<all, off>",  # no open sessions
}

# Notifications that mean "Claude waits for you". permission_prompt and elicitation_dialog are left
# out on purpose: they arrive ~6 s late, possibly after you already answered, and the
# PermissionRequest / Elicitation events already cover them the moment they appear.
attentionNotificationTypes = {"agent_needs_input"}

# Hook events this script listens to. SessionEnd runs synchronously (Claude waits for it, briefly) so the
# light is updated before Claude exits; all others are async and never slow a session down.
hookEventNames = [
    "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure",
    "PermissionRequest", "Notification", "Elicitation", "ElicitationResult", "Stop", "StopFailure",
    "Interrupt", "SessionEnd",
]
hookMarker = "trafficlight.py"  # any hook command containing this belongs to us (also older installs)

# Programs between Claude and this hook that aren't Claude itself (shells, Python launchers).
intermediateProgramNames = {"sh", "bash", "zsh", "dash", "fish", "cmd", "powershell", "pwsh",
                            "python", "python3", "pythonw", "py"}

# USB identity of the light (ch55xduino's pid.codes ID; the serial number string tells it apart).
usbVendorId, usbProductId, usbSerialNumber = "1209", "C550", "TrafficLight"

macLaunchAgentLabel = "com.toytronics.trafficlight.watcher"
linuxServiceName = "trafficlight-watcher.service"
linuxUdevRulePath = "/etc/udev/rules.d/70-trafficlight.rules"
linuxUdevRule = ('SUBSYSTEM=="tty", ATTRS{idVendor}=="1209", ATTRS{idProduct}=="c550", '
                 'ATTRS{serial}=="TrafficLight", TAG+="uaccess", MODE="0660", ENV{ID_MM_DEVICE_IGNORE}="1"')


# ================================================================ session states
def stateForHookEvent(hookInput):
    """Returns the session's new state, "ended", or None when the event changes nothing."""
    eventName = hookInput.get("hook_event_name", "")
    toolName = hookInput.get("tool_name", "")

    if eventName == "SessionEnd":
        return "ended"
    if eventName in ("SessionStart", "Stop", "StopFailure", "Interrupt"):
        return idleState
    if eventName in ("PermissionRequest", "Elicitation"):
        return attentionState
    if eventName == "PreToolUse":
        # AskUserQuestion is a tool call that waits for your answer.
        return attentionState if toolName == "AskUserQuestion" else workingState
    if eventName in ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "ElicitationResult"):
        return workingState
    if eventName == "Notification":
        if hookInput.get("notification_type") in attentionNotificationTypes:
            return attentionState
        return None
    return None


def sessionFilePath(sessionId):
    safeSessionId = "".join(character for character in sessionId if character.isalnum() or character in "-_")
    return os.path.join(sessionDirectory, safeSessionId + ".json")


def recordSessionState(sessionId, newState, hookInput):
    path = sessionFilePath(sessionId)
    if newState == "ended":
        if os.path.exists(path):
            os.remove(path)
        return
    previousRecord = readJson(path) or {}
    # Look up the Claude process once per session; it doesn't change.
    claudeProcess = previousRecord.get("claudeProcessId") or claudeProcessId()
    record = {"state": newState, "claudeProcessId": claudeProcess, "updated": time.time()}

    # No hook fires when you click Allow; the next one (PostToolUse) only comes when the approved tool has
    # finished. So for a Bash command, remember which programs Claude runs while the dialog is open and a
    # distinctive piece of the command: once Claude starts a new program whose command line contains that
    # piece, the command was approved and is running, and the watcher switches this session to yellow.
    # (Any new program at all was too loose: Claude starts other helpers while a dialog is open.)
    # Not on Windows: there the command lines of other processes aren't readable without extra tools.
    isPermissionDialog = hookInput.get("hook_event_name") == "PermissionRequest"
    commandFingerprint = fingerprintOfCommand((hookInput.get("tool_input") or {}).get("command", ""))
    if isPermissionDialog and claudeProcess and commandFingerprint:
        childrenAtRequest = childProcesses(claudeProcess)
        if childrenAtRequest is not None:
            record["permissionDialog"] = {
                "toolName": hookInput.get("tool_name", ""),
                "commandFingerprint": commandFingerprint,
                "childProcessIdsWhenAsked": sorted(childrenAtRequest),
            }
    writeJson(path, record)


def fingerprintOfCommand(command):
    """The longest run of plain characters (letters, digits, _ . / -) in the command's first line, at most
    40 long: survives any shell quoting, so it shows up in the command line of the process that runs it."""
    if not isinstance(command, str):
        return ""
    firstLine = command.strip().split("\n", 1)[0]
    plainRuns = re.findall(r"[A-Za-z0-9_./-]+", firstLine)
    longestRun = max(plainRuns, key=len, default="")
    return longestRun[:40] if len(longestRun) >= 4 else ""


def switchApprovedSessionsToWorking(sessions):
    """Watcher heuristic: a session waiting on a Bash permission dialog whose Claude process started a
    new program running that command has been approved, and the command is running."""
    for sessionId, record in sessions.items():
        permissionDialog = record.get("permissionDialog")
        if record["state"] != attentionState or not permissionDialog:
            continue
        currentChildren = childProcesses(record["claudeProcessId"])
        if currentChildren is None:
            continue
        childrenWhenAsked = set(permissionDialog["childProcessIdsWhenAsked"])
        fingerprint = permissionDialog.get("commandFingerprint", "")
        newPrograms = {processId: commandLine for processId, commandLine in currentChildren.items()
                       if processId not in childrenWhenAsked and not isOwnHookProcess(commandLine)}
        if os.path.exists(debugFlagPath):
            loggedProcessIds = set(permissionDialog.get("loggedProcessIds", []))
            for processId, commandLine in newPrograms.items():
                if processId not in loggedProcessIds:
                    matches = fingerprint in commandLine
                    logError(f"debug: dialog open, new program {processId}, fingerprint {fingerprint!r} "
                             f"{'found' if matches else 'NOT found'}, ends: ...{commandLine[-200:]}")
                    loggedProcessIds.add(processId)
            permissionDialog["loggedProcessIds"] = sorted(loggedProcessIds)
            writeJson(sessionFilePath(sessionId), record)
        approvedCommandIsRunning = any(fingerprint in commandLine for commandLine in newPrograms.values())
        if approvedCommandIsRunning:
            record["state"] = workingState
            record["updated"] = time.time()
            del record["permissionDialog"]
            writeJson(sessionFilePath(sessionId), record)


def openSessions():
    """All recorded sessions whose Claude process still runs. Dead ones are removed."""
    sessions = {}
    for path in glob.glob(os.path.join(sessionDirectory, "*.json")):
        record = readJson(path)
        if record is None:
            continue
        if not processIsAlive(record.get("claudeProcessId")):
            os.remove(path)
            continue
        sessions[os.path.basename(path)[:-5]] = record
    return sessions


def combinedState(sessions):
    statesInUse = {record["state"] for record in sessions.values()}
    for state in statesByPriority:
        if state in statesInUse:
            return state
    return None


# ================================================================ processes
def normalizedProgramName(programName):
    name = os.path.basename(programName.strip()).lower().lstrip("-")
    return name[:-4] if name.endswith(".exe") else name


if isWindows:
    class ProcessEntry(ctypes.Structure):
        _fields_ = [("size", ctypes.wintypes.DWORD), ("usageCount", ctypes.wintypes.DWORD),
                    ("processId", ctypes.wintypes.DWORD), ("defaultHeapId", ctypes.c_size_t),
                    ("moduleId", ctypes.wintypes.DWORD), ("threadCount", ctypes.wintypes.DWORD),
                    ("parentProcessId", ctypes.wintypes.DWORD), ("basePriority", ctypes.c_long),
                    ("flags", ctypes.wintypes.DWORD), ("executableName", ctypes.c_wchar * 260)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
    kernel32.CreateFileW.restype = ctypes.wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
                                     ctypes.c_void_p, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
                                     ctypes.wintypes.HANDLE]
    invalidHandleValue = ctypes.wintypes.HANDLE(-1).value

    def windowsProcessTable():
        """{process id: (parent process id, program name)} of every running process."""
        snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if not snapshot or snapshot == invalidHandleValue:
            return {}
        table = {}
        try:
            entry = ProcessEntry()
            entry.size = ctypes.sizeof(ProcessEntry)
            hasEntry = kernel32.Process32FirstW(ctypes.wintypes.HANDLE(snapshot), ctypes.byref(entry))
            while hasEntry:
                table[entry.processId] = (entry.parentProcessId, entry.executableName)
                hasEntry = kernel32.Process32NextW(ctypes.wintypes.HANDLE(snapshot), ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(ctypes.wintypes.HANDLE(snapshot))
        return table


def parentProcessId(processId):
    """(parent process id, program name) of a process, or (None, "") when it can't be told."""
    if isWindows:
        parentId, programName = windowsProcessTable().get(processId, (None, ""))
        return parentId, programName
    try:
        output = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(processId)],
                                capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, ""
    if not output:
        return None, ""
    parentId, _, command = output.partition(" ")
    return int(parentId), command.strip()


def claudeProcessId():
    """The Claude Code process that ran this hook: the first ancestor that isn't a shell or Python launcher."""
    processId = os.getppid()
    for _ in range(6):
        parentId, programName = parentProcessId(processId)
        if not programName:
            return None  # can't tell: better no process id (session kept until SessionEnd) than the wrong one
        if normalizedProgramName(programName) not in intermediateProgramNames:
            return processId
        if not parentId or parentId <= 1:
            break
        processId = parentId
    return None


def childProcesses(parentId):
    """{process id: command line} of the processes the given process started directly; None if unknown."""
    if isWindows:
        return None
    try:
        output = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,args="],
                                capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    children = {}
    for line in output.splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[1] == str(parentId):
            children[int(fields[0])] = fields[2] if len(fields) == 3 else ""
    return children


def isOwnHookProcess(commandLine):
    return hookMarker in commandLine


def processIsAlive(processId):
    if not processId:
        return True  # unknown: keep the session rather than drop a live one
    if isWindows:
        # (os.kill(pid, 0) would send Ctrl+C on Windows)
        handle = kernel32.OpenProcess(0x1000, False, processId)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            exitCode = ctypes.wintypes.DWORD()
            kernel32.GetExitCodeProcess(ctypes.wintypes.HANDLE(handle), ctypes.byref(exitCode))
            return exitCode.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(ctypes.wintypes.HANDLE(handle))
    try:
        os.kill(processId, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stopProcess(processId):
    if not processId or not processIsAlive(processId):
        return
    if isWindows:
        handle = kernel32.OpenProcess(0x1, False, processId)  # PROCESS_TERMINATE
        if handle:
            kernel32.TerminateProcess(ctypes.wintypes.HANDLE(handle), 0)
            kernel32.CloseHandle(ctypes.wintypes.HANDLE(handle))
    else:
        import signal
        os.kill(processId, signal.SIGTERM)


# ================================================================ finding the light
def lightPorts():
    """[(port, identity)] of every TrafficLight plugged in. The identity changes when a light is unplugged
    and plugged in again, so it gets the current state even if the port name is the same."""
    if isMac:
        return [(portPath, macDeviceIdentity(portPath)) for portPath in sorted(glob.glob("/dev/cu.usbmodemTrafficLight*"))]
    if isLinux:
        return linuxLightPorts()
    if isWindows:
        return [(portName, portName) for portName in windowsLightPorts()]
    return []


def macDeviceIdentity(portPath):
    """Inode and device number: the node is recreated on every plug-in. (Not the timestamps: those change
    every time the port is opened.)"""
    deviceStatus = os.stat(portPath)
    return f"{deviceStatus.st_ino}-{deviceStatus.st_rdev}"


def readTextFile(path):
    try:
        with open(path) as file:
            return file.read().strip()
    except OSError:
        return ""


def linuxLightPorts():
    """USB CDC ports (/dev/ttyACM*) whose USB device reports the serial number "TrafficLight"."""
    ports = []
    for ttyPath in sorted(glob.glob("/sys/class/tty/ttyACM*")):
        usbDevicePath = os.path.realpath(os.path.join(ttyPath, "device", ".."))
        if readTextFile(os.path.join(usbDevicePath, "serial")) != usbSerialNumber:
            continue
        busNumber = readTextFile(os.path.join(usbDevicePath, "busnum"))
        deviceNumber = readTextFile(os.path.join(usbDevicePath, "devnum"))  # new number on every plug-in
        ports.append(("/dev/" + os.path.basename(ttyPath), f"{busNumber}-{deviceNumber}"))
    return ports


def windowsRegistrySubkeys(key):
    index = 0
    while True:
        try:
            yield winreg.EnumKey(key, index)
        except OSError:
            return
        index += 1


def windowsLightPorts():
    """COM ports of TrafficLights that are plugged in, from the registry: the USB device with serial number
    "TrafficLight" is composite, its serial port is the child (…&MI_00) whose instance id starts with the
    parent's ParentIdPrefix. Only ports listed in HARDWARE\\DEVICEMAP\\SERIALCOMM are present right now."""
    presentPorts = set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as serialKey:
            index = 0
            while True:
                try:
                    presentPorts.add(str(winreg.EnumValue(serialKey, index)[1]).upper())
                except OSError:
                    break
                index += 1
    except OSError:
        return []
    usbEnumerationPath = r"SYSTEM\CurrentControlSet\Enum\USB"
    deviceKeyName = f"VID_{usbVendorId}&PID_{usbProductId}"
    parentPrefixes = []
    candidatePorts = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, usbEnumerationPath) as usbKey:
            for keyName in windowsRegistrySubkeys(usbKey):
                if not keyName.upper().startswith(deviceKeyName):
                    continue
                with winreg.OpenKey(usbKey, keyName) as deviceKey:
                    for instanceName in windowsRegistrySubkeys(deviceKey):
                        with winreg.OpenKey(deviceKey, instanceName) as instanceKey:
                            if keyName.upper() == deviceKeyName and instanceName == usbSerialNumber:
                                try:
                                    parentPrefixes.append(winreg.QueryValueEx(instanceKey, "ParentIdPrefix")[0])
                                except OSError:
                                    pass
                            try:
                                with winreg.OpenKey(instanceKey, "Device Parameters") as parametersKey:
                                    portName = str(winreg.QueryValueEx(parametersKey, "PortName")[0]).upper()
                            except OSError:
                                continue
                            isComposite = "&MI_" in keyName.upper()
                            candidatePorts.append((portName, instanceName, isComposite))
    except OSError:
        return []
    ports = set()
    for portName, instanceName, isComposite in candidatePorts:
        belongsToTrafficLight = (instanceName.startswith(tuple(parentPrefixes)) if isComposite and parentPrefixes
                                 else instanceName == usbSerialNumber or isComposite)
        if belongsToTrafficLight and portName in presentPorts:
            ports.add(portName)
    return sorted(ports)


# ================================================================ serial port
class SerialPort:
    """The light's USB serial port, opened at 115200 baud. (Never 1200: that tells it to start the bootloader.)"""

    def __init__(self, portName):
        self.portName = portName
        if isWindows:
            self.openOnWindows()
        else:
            self.openOnPosix()

    def openOnPosix(self):
        self.handle = os.open(self.portName, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attributes = termios.tcgetattr(self.handle)
        attributes[0] = 0  # raw input
        attributes[1] = 0  # raw output
        attributes[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attributes[3] = 0  # no echo, no line editing
        attributes[4] = attributes[5] = termios.B115200
        termios.tcsetattr(self.handle, termios.TCSANOW, attributes)
        termios.tcflush(self.handle, termios.TCIFLUSH)

    def openOnWindows(self):
        class DeviceControlBlock(ctypes.Structure):
            _fields_ = [("length", ctypes.wintypes.DWORD), ("baudRate", ctypes.wintypes.DWORD),
                        ("flags", ctypes.wintypes.DWORD), ("reserved", ctypes.wintypes.WORD),
                        ("xonLimit", ctypes.wintypes.WORD), ("xoffLimit", ctypes.wintypes.WORD),
                        ("byteSize", ctypes.c_ubyte), ("parity", ctypes.c_ubyte), ("stopBits", ctypes.c_ubyte),
                        ("xonCharacter", ctypes.c_char), ("xoffCharacter", ctypes.c_char),
                        ("errorCharacter", ctypes.c_char), ("endOfFileCharacter", ctypes.c_char),
                        ("eventCharacter", ctypes.c_char), ("reserved1", ctypes.wintypes.WORD)]

        class CommunicationTimeouts(ctypes.Structure):
            _fields_ = [(name, ctypes.wintypes.DWORD) for name in
                        ("readInterval", "readTotalMultiplier", "readTotalConstant",
                         "writeTotalMultiplier", "writeTotalConstant")]

        handle = kernel32.CreateFileW("\\\\.\\" + self.portName, 0xC0000000, 0, None, 3, 0, None)
        if not handle or handle == invalidHandleValue:
            raise OSError(f"can't open {self.portName} (error {ctypes.get_last_error()}; in use by another program?)")
        self.handle = ctypes.wintypes.HANDLE(handle)
        controlBlock = DeviceControlBlock()
        controlBlock.length = ctypes.sizeof(DeviceControlBlock)
        kernel32.GetCommState(self.handle, ctypes.byref(controlBlock))
        controlBlock.baudRate = 115200
        controlBlock.byteSize, controlBlock.parity, controlBlock.stopBits = 8, 0, 0
        controlBlock.flags = 0x0001 | 0x0010 | 0x1000  # binary mode, DTR on, RTS on
        if not kernel32.SetCommState(self.handle, ctypes.byref(controlBlock)):
            self.close()
            raise OSError(f"can't configure {self.portName} (error {ctypes.get_last_error()})")
        timeouts = CommunicationTimeouts(0xFFFFFFFF, 0, 0, 0, 1000)  # reads return at once, writes give up after 1 s
        kernel32.SetCommTimeouts(self.handle, ctypes.byref(timeouts))
        kernel32.PurgeComm(self.handle, 0x0008)  # PURGE_RXCLEAR

    def write(self, text):
        data = text.encode()
        if isWindows:
            bytesWritten = ctypes.wintypes.DWORD()
            if not kernel32.WriteFile(self.handle, data, len(data), ctypes.byref(bytesWritten), None):
                raise OSError(f"write to {self.portName} failed (error {ctypes.get_last_error()})")
        else:
            os.write(self.handle, data)
            termios.tcdrain(self.handle)

    def readAvailable(self):
        if isWindows:
            buffer = ctypes.create_string_buffer(64)
            bytesRead = ctypes.wintypes.DWORD()
            kernel32.ReadFile(self.handle, buffer, 64, ctypes.byref(bytesRead), None)
            return buffer.raw[:bytesRead.value]
        try:
            return os.read(self.handle, 64)
        except BlockingIOError:
            return b""

    def readLine(self, timeoutSeconds):
        answer, deadline = b"", time.time() + timeoutSeconds
        while time.time() < deadline and not answer.endswith(b"\n"):
            chunk = self.readAvailable()
            if chunk:
                answer += chunk
            else:
                time.sleep(0.01)
        return answer.decode(errors="replace").strip()

    def close(self):
        if self.handle is None:
            return
        if isWindows:
            kernel32.CloseHandle(self.handle)
        else:
            os.close(self.handle)
        self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exceptionDetails):
        self.close()


def sendToPort(portName, command):
    if isDryRun:
        print(f"send {command} to {portName}")
        return
    with SerialPort(portName) as port:
        port.write(command)


def exchangeWithPort(portName, command, timeoutSeconds=1.0):
    """Sends one command and returns the light's answer ("" if none)."""
    with SerialPort(portName) as port:
        port.write(command)
        return port.readLine(timeoutSeconds)


def updateLights(command):
    """Sends the command to every TrafficLight that doesn't show it yet.

    Repeating a command would restart a blink, so a light only gets it when the command changed or the
    light was plugged in again since the last send."""
    lastSent = readJson(lastSentFilePath) or {}
    updatedLastSent = {}
    for portName, identity in lightPorts():
        alreadyShowing = lastSent.get(portName) == {"command": command, "identity": identity}
        if not alreadyShowing:
            sendToPort(portName, command)
        updatedLastSent[portName] = {"command": command, "identity": identity}
    if updatedLastSent != lastSent:  # the watcher calls this every second: don't rewrite an unchanged file
        writeJson(lastSentFilePath, updatedLastSent)


# ================================================================ files and locking
def readJson(path):
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def writeJson(path, value, indent=None):
    temporaryPath = path + ".tmp"
    with open(temporaryPath, "w", encoding="utf-8") as file:
        json.dump(value, file, indent=indent)
        if indent:
            file.write("\n")
    os.replace(temporaryPath, path)


def logError(message):
    try:
        if os.path.exists(errorLogPath) and os.path.getsize(errorLogPath) > maximumErrorLogBytes:
            os.remove(errorLogPath)
        with open(errorLogPath, "a", encoding="utf-8") as file:
            file.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message.rstrip() + "\n")
    except OSError:
        pass


class StateLock:
    """Only one hook at a time reads and updates the state (sessions run hooks in parallel)."""

    def __enter__(self):
        self.lockFile = open(lockFilePath, "a+")
        if isWindows:
            while True:
                try:
                    self.lockFile.seek(0)
                    msvcrt.locking(self.lockFile.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.02)
        else:
            fcntl.flock(self.lockFile, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exceptionDetails):
        if isWindows:
            self.lockFile.seek(0)
            msvcrt.locking(self.lockFile.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(self.lockFile, fcntl.LOCK_UN)
        self.lockFile.close()


# ================================================================ hook, watcher, status
def handleHook():
    hookInput = json.load(sys.stdin)
    sessionId = hookInput.get("session_id")
    newState = stateForHookEvent(hookInput)
    if not sessionId or newState is None:
        return
    with StateLock():
        recordSessionState(sessionId, newState, hookInput)
        updateLights(lightCommandForState[combinedState(openSessions())])


def restartWatcherWithNewCode(scriptPath):
    if isWindows:
        # os.execv mangles paths with spaces on Windows: start a fresh copy instead and leave
        subprocess.Popen([windowsBackgroundPython(), scriptPath, "watch"], **windowsDetachedProcessOptions())
        sys.exit(0)
    os.execv(sys.executable, [sys.executable, scriptPath, "watch"])


def watchForLights():
    """Runs forever (started at login by the system, see installWatcher).

    Every second: if a light was plugged in (or in again), it gets the current state right away instead of
    waiting for the next hook. Sessions whose Claude process died are dropped here too, so a crashed session
    can't leave the light yellow or red. Restarts itself when this file is edited."""
    scriptPath = os.path.abspath(__file__)
    scriptModificationTime = os.path.getmtime(scriptPath)
    with open(watcherProcessIdFilePath, "w") as file:
        file.write(str(os.getpid()))
    while True:
        try:
            scriptWasEdited = os.path.getmtime(scriptPath) != scriptModificationTime
            if scriptWasEdited:
                restartWatcherWithNewCode(scriptPath)
            with StateLock():
                if lightPorts():
                    sessions = openSessions()
                    switchApprovedSessionsToWorking(sessions)
                    updateLights(lightCommandForState[combinedState(sessions)])
                elif readJson(lastSentFilePath):
                    writeJson(lastSentFilePath, {})  # forget unplugged lights, so a re-plug always gets the state
        except FileNotFoundError:
            if not os.path.exists(scriptPath):
                return  # uninstalled
        except Exception:
            logError(traceback.format_exc())
            time.sleep(watchErrorPauseSeconds)  # e.g. port not ready yet: try again, without flooding the log
        time.sleep(watchIntervalSeconds)


def printStatus():
    with StateLock():
        sessions = openSessions()
    for sessionId, record in sorted(sessions.items(), key=lambda item: item[1]["updated"]):
        age = time.time() - record["updated"]
        processId = record.get("claudeProcessId")
        _, programName = parentProcessId(processId) if processId else (None, "unknown")
        print(f"{record['state']:9s}  {age:7.0f} s ago  pid {processId} ({programName})  {sessionId}")
    state = combinedState(sessions)
    print(f"combined: {state or 'no sessions'} -> {lightCommandForState[state]}")
    print("lights:", ", ".join(portName for portName, _ in lightPorts()) or "none plugged in")


def resetEverything():
    with StateLock():
        for path in glob.glob(os.path.join(sessionDirectory, "*.json")):
            os.remove(path)
        if os.path.exists(lastSentFilePath):
            os.remove(lastSentFilePath)
        updateLights(lightCommandForState[None])
    print("all sessions forgotten, light off")


def testLights():
    """Finds the lights, asks each for its firmware version and cycles the colours. Exit code 1 if none works."""
    ports = [portName for portName, _ in lightPorts()]
    if not ports:
        print("No TrafficLight found.")
        printPortAdvice()
        return 1
    allWork = True
    with StateLock():
        for portName in ports:
            try:
                print(f"{portName}: {exchangeWithPort(portName, '<id>') or '(no answer)'}")
                for command in ("<red, solid>", "<yellow, solid>", "<green, solid>", "<all, blink>"):
                    print(f"  {command} -> {exchangeWithPort(portName, command) or '(no answer)'}")
                    time.sleep(0.8 if "blink" not in command else 2.0)
            except OSError as error:
                print(f"{portName}: {error}")
                printPortAdvice()
                allWork = False
        if os.path.exists(lastSentFilePath):
            os.remove(lastSentFilePath)  # so the current state is sent again right away
        if allWork:
            updateLights(lightCommandForState[combinedState(openSessions())])
    print("Done: the light shows the current state again." if allWork else "The light didn't work, see above.")
    return 0 if allWork else 1


def printPortAdvice():
    if isLinux:
        print("Linux: check `ls /dev/ttyACM*`. If the port exists but can't be opened, allow your user to use it\n"
              f"(then unplug and plug the light in again):\n"
              f"  echo '{linuxUdevRule}' | sudo tee {linuxUdevRulePath}\n"
              f"  sudo udevadm control --reload-rules\n"
              f"or add yourself to the serial port group: sudo usermod -aG dialout $USER (log out and in again).")
    elif isMac:
        print("macOS: the light appears as /dev/cu.usbmodemTrafficLight1. Check `ls /dev/cu.usbmodem*`.")
    elif isWindows:
        print("Windows: the light appears as a COM port (Device Manager > Ports, 'USB Serial Device'). "
              "Close any other program that has it open (serial monitors, Arduino IDE).")


# ================================================================ install / uninstall
def claudeSettingsPath():
    configurationDirectory = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(configurationDirectory, "settings.json")


def windowsBackgroundPython():
    """pythonw.exe next to python.exe runs without a console window."""
    windowlessPython = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return windowlessPython if os.path.exists(windowlessPython) else sys.executable


def windowsDetachedProcessOptions():
    detachedProcess, newProcessGroup, noWindow = 0x00000008, 0x00000200, 0x08000000
    return {"creationflags": detachedProcess | newProcessGroup | noWindow, "close_fds": True,
            "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}


def stablePythonPath():
    """The Python running this script, preferably through a stable link: Homebrew's sys.executable points
    into a versioned folder (python@3.15) that disappears on the next upgrade; /opt/homebrew/bin/python3
    doesn't."""
    if isWindows:
        return sys.executable
    for linkName in ("python3", "python"):
        linkPath = shutil.which(linkName)
        if linkPath and os.path.realpath(linkPath) == os.path.realpath(sys.executable):
            return linkPath
    return sys.executable


def hookDefinition():
    """Exec form (program + argument list, no shell): no quoting problems with spaces or backslashes, and the
    same on every system (Git Bash or PowerShell on Windows doesn't matter)."""
    return {"type": "command", "command": stablePythonPath(), "args": [installedScriptPath, "hook"]}


def hookDescription():
    return " ".join(shlex.quote(part) for part in [stablePythonPath(), installedScriptPath, "hook"])


def isTrafficLightHook(hook):
    return hookMarker in json.dumps(hook)  # command or args mention trafficlight.py


def withoutTrafficLightHooks(settings):
    """A copy of the settings with every hook whose command mentions trafficlight.py removed."""
    settings = json.loads(json.dumps(settings))
    allHooks = settings.get("hooks")
    if not isinstance(allHooks, dict):
        return settings
    for eventName in list(allHooks):
        keptGroups = []
        for group in allHooks[eventName] or []:
            keptHooks = [hook for hook in group.get("hooks", []) if not isTrafficLightHook(hook)]
            if keptHooks:
                keptGroups.append(dict(group, hooks=keptHooks))
        if keptGroups:
            allHooks[eventName] = keptGroups
        else:
            del allHooks[eventName]
    if not allHooks:
        del settings["hooks"]
    return settings


def withTrafficLightHooks(settings):
    settings = withoutTrafficLightHooks(settings)
    allHooks = settings.setdefault("hooks", {})
    for eventName in hookEventNames:
        hook = hookDefinition()
        if eventName == "SessionEnd":
            hook["timeout"] = 2
        else:
            hook["async"] = True
            hook["timeout"] = 5
        allHooks.setdefault(eventName, []).append({"hooks": [hook]})
    return settings


def loadClaudeSettings():
    path = claudeSettingsPath()
    if not os.path.exists(path):
        return {}
    settings = readJson(path)
    if not isinstance(settings, dict):
        raise SystemExit(f"{path} isn't valid JSON; fix it first (nothing was changed).")
    return settings


def saveClaudeSettings(settings):
    path = claudeSettingsPath()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        backupPath = path + time.strftime(".trafficlight-backup-%Y%m%d-%H%M%S")
        shutil.copy2(path, backupPath)
        print(f"  backup of the old settings: {backupPath}")
    writeJson(path, settings, indent=2)


def runQuietly(command):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as error:
        return subprocess.CompletedProcess(command, 1, "", str(error))


def macLaunchAgentPath():
    return os.path.expanduser(f"~/Library/LaunchAgents/{macLaunchAgentLabel}.plist")


def linuxServicePath():
    configurationHome = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(configurationHome, "systemd", "user", linuxServiceName)


def windowsStartupFilePath():
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs",
                        "Startup", "TrafficLight watcher.cmd")


def watcherDescription():
    if isMac:
        return f"LaunchAgent {macLaunchAgentPath()}"
    if isLinux:
        return f"systemd user service {linuxServicePath()}"
    if isWindows:
        return f"startup file {windowsStartupFilePath()} (starts pythonw at login)"
    return "none (unsupported system)"


def installWatcher():
    """Starts `trafficlight.py watch` now and at every login. Returns a problem description or None."""
    pythonPath, scriptPath = stablePythonPath(), installedScriptPath
    if isMac:
        plistPath = macLaunchAgentPath()
        os.makedirs(os.path.dirname(plistPath), exist_ok=True)
        with open(plistPath, "w") as file:
            file.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{macLaunchAgentLabel}</string>
    <key>ProgramArguments</key>
    <array><string>{pythonPath}</string><string>{scriptPath}</string><string>watch</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ProcessType</key><string>Background</string>
    <key>StandardErrorPath</key><string>{os.path.join(stateDirectory, "watcher.log")}</string>
</dict>
</plist>
""")
        domain = f"gui/{os.getuid()}"
        runQuietly(["launchctl", "bootout", domain, plistPath])
        result = runQuietly(["launchctl", "bootstrap", domain, plistPath])
        return None if result.returncode == 0 else f"launchctl bootstrap failed: {result.stderr.strip()}"
    if isLinux:
        if not shutil.which("systemctl"):
            return ("no systemd: start `trafficlight.py watch` at login yourself (hooks work without it, but a "
                    "re-plugged light waits for the next hook)")
        servicePath = linuxServicePath()
        os.makedirs(os.path.dirname(servicePath), exist_ok=True)
        with open(servicePath, "w") as file:
            file.write(f"""[Unit]
Description=TrafficLight watcher (Claude Code session state on a USB light)

[Service]
ExecStart="{pythonPath}" "{scriptPath}" watch
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
""")
        runQuietly(["systemctl", "--user", "daemon-reload"])
        result = runQuietly(["systemctl", "--user", "enable", "--now", linuxServiceName])
        if result.returncode == 0:
            runQuietly(["systemctl", "--user", "restart", linuxServiceName])  # pick up a new version
            return None
        return f"systemctl --user enable failed: {result.stderr.strip()}"
    if isWindows:
        stopWindowsWatcher()
        startupFilePath = windowsStartupFilePath()
        os.makedirs(os.path.dirname(startupFilePath), exist_ok=True)
        with open(startupFilePath, "w") as file:
            file.write(f'@echo off\r\nstart "" "{windowsBackgroundPython()}" "{scriptPath}" watch\r\n')
        subprocess.Popen([windowsBackgroundPython(), scriptPath, "watch"], **windowsDetachedProcessOptions())
        return None
    return "unsupported system: no background watcher"


def stopWindowsWatcher():
    try:
        with open(watcherProcessIdFilePath) as file:
            stopProcess(int(file.read().strip()))
    except (OSError, ValueError):
        pass


def removeWatcher():
    if isMac:
        plistPath = macLaunchAgentPath()
        runQuietly(["launchctl", "bootout", f"gui/{os.getuid()}", plistPath])
        if os.path.exists(plistPath):
            os.remove(plistPath)
    elif isLinux:
        if shutil.which("systemctl"):
            runQuietly(["systemctl", "--user", "disable", "--now", linuxServiceName])
        if os.path.exists(linuxServicePath()):
            os.remove(linuxServicePath())
            runQuietly(["systemctl", "--user", "daemon-reload"])
    elif isWindows:
        stopWindowsWatcher()
        if os.path.exists(windowsStartupFilePath()):
            os.remove(windowsStartupFilePath())


def printSettingsChange(before, after):
    hadOldTrafficLightHooks = withoutTrafficLightHooks(before) != before
    eventsWithOtherHooks = set(withoutTrafficLightHooks(before).get("hooks") or {}) & set(hookEventNames)
    print(f"  Claude Code settings: {claudeSettingsPath()}")
    print(f"  hooks for {len(hookEventNames)} events, each running: {hookDescription()}")
    if hadOldTrafficLightHooks:
        print("  (replaces the TrafficLight hooks already there)")
    print(f"  (all other settings and hooks are kept; events that also have other hooks: "
          f"{', '.join(sorted(eventsWithOtherHooks)) or 'none'})")


def installEverything(arguments):
    isDryRunInstall = "--dry-run" in arguments
    if not (isMac or isLinux or isWindows):
        print(f"Unsupported system: {sys.platform}")
        return 1
    if sys.version_info < (3, 8):
        print("Python 3.8 or newer is needed.")
        return 1
    settingsBefore = loadClaudeSettings()
    settingsAfter = withTrafficLightHooks(settingsBefore)
    print(f"TrafficLight {trafficLightVersion} install{' (dry run: nothing is changed)' if isDryRunInstall else ''}:")
    print(f"  program: {installedScriptPath}  (Python: {stablePythonPath()})")
    printSettingsChange(settingsBefore, settingsAfter)
    print(f"  background watcher: {watcherDescription()}")
    if isDryRunInstall:
        return 0

    os.makedirs(installDirectory, exist_ok=True)
    os.makedirs(sessionDirectory, exist_ok=True)
    if os.path.abspath(__file__) != os.path.abspath(installedScriptPath):
        shutil.copy2(os.path.abspath(__file__), installedScriptPath)
    saveClaudeSettings(settingsAfter)
    problem = installWatcher()
    print("Installed." + (f" Watcher problem: {problem}" if problem else ""))
    ports = [portName for portName, _ in lightPorts()]
    print("Light:", ", ".join(ports) if ports else "none found right now")
    if not ports:
        printPortAdvice()
    print("Claude Code picks up the hooks by itself; if a running session doesn't, restart it.")
    return 0


def uninstallEverything(arguments):
    isDryRunUninstall = "--dry-run" in arguments
    settingsBefore = loadClaudeSettings()
    settingsAfter = withoutTrafficLightHooks(settingsBefore)
    print(f"TrafficLight uninstall{' (dry run: nothing is changed)' if isDryRunUninstall else ''}:")
    print(f"  remove TrafficLight hooks from {claudeSettingsPath()}"
          + ("" if settingsAfter != settingsBefore else " (none there)"))
    print(f"  remove the background watcher: {watcherDescription()}")
    print(f"  delete {stateDirectory}")
    if isDryRunUninstall:
        return 0
    if settingsAfter != settingsBefore:
        saveClaudeSettings(settingsAfter)
    removeWatcher()
    try:
        with StateLock():
            for portName, _ in lightPorts():
                sendToPort(portName, lightCommandForState[None])
    except Exception:
        pass
    shutil.rmtree(stateDirectory, ignore_errors=True)
    print("Uninstalled. The light is off; you can unplug it.")
    return 0


# ================================================================ main
def main(arguments):
    os.makedirs(sessionDirectory, exist_ok=True)
    action = arguments[0] if arguments else ""
    if action == "hook":
        try:
            handleHook()
        except Exception:
            logError(traceback.format_exc())
        return 0  # always: a non-zero exit could block or change what Claude does
    actions = {
        "install": lambda: installEverything(arguments[1:]),
        "uninstall": lambda: uninstallEverything(arguments[1:]),
        "test": testLights,
        "status": lambda: printStatus() or 0,
        "reset": lambda: resetEverything() or 0,
        "watch": lambda: watchForLights() or 0,
        "version": lambda: print(f"TrafficLight {trafficLightVersion}") or 0,
    }
    if action in actions:
        return actions[action]()
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
