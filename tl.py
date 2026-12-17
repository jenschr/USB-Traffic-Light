#!/usr/bin/env python3
"""Send one command to the TrafficLight and print its answer. macOS, Linux and Windows, standard library only
(uses the port finding and serial code in trafficlight.py next to this file).

  python3 tl.py red solid        python3 tl.py yellow blink      python3 tl.py green slowpulse
  python3 tl.py all off          python3 tl.py id                python3 tl.py boot
  python3 tl.py bright           python3 tl.py bright 255 255 60   (maximum red, yellow, green; saved on the chip)
  python3 tl.py --port COM5 red pulse          python3 tl.py --port /dev/ttyACM0 all on

Without --port it uses the TrafficLight it finds (there must be exactly one).
Exit code 0 when the light answered "ok" (or an id), 1 when there was no answer or an error.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trafficlight  # noqa: E402


def findPort():
    ports = [portName for portName, _ in trafficlight.lightPorts()]
    if len(ports) == 1:
        return ports[0]
    if not ports:
        print("No TrafficLight found.")
        trafficlight.printPortAdvice()
    else:
        print(f"Found {len(ports)} TrafficLights {ports}: pick one with --port.")
    sys.exit(1)


def main(arguments):
    portName = None
    if arguments[:1] == ["--port"] and len(arguments) >= 2:
        portName, arguments = arguments[1], arguments[2:]
    if not arguments:
        sys.exit(__doc__)
    command = "<" + ", ".join(arguments) + ">"
    portName = portName or findPort()
    try:
        answer = trafficlight.exchangeWithPort(portName, command)
    except OSError as error:
        print(f"{portName}: {error}")
        trafficlight.printPortAdvice()
        return 1
    print(command, "->", answer or "(no answer)")
    commandFailed = not answer or answer.startswith("err")
    return 1 if commandFailed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
