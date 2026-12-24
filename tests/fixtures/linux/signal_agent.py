"""Stand-in agent for the signal tests: records it is ready, then waits for SIGINT or SIGTERM.

usage: signal_agent.py READY_FILE MARKER_FILE
Writes its pid to READY_FILE once its handlers are installed. On SIGINT it writes "INT" to
MARKER_FILE and exits 42; on SIGTERM it writes "TERM" and exits 43. It gives up after 60 s.
"""
import os
import signal
import sys
import time

ready, marker = sys.argv[1], sys.argv[2]


def done(name, code):
    with open(marker, "w") as fh:
        fh.write(name)
    os._exit(code)


signal.signal(signal.SIGINT, lambda *a: done("INT", 42))
signal.signal(signal.SIGTERM, lambda *a: done("TERM", 43))
with open(ready, "w") as fh:
    fh.write(str(os.getpid()))
end = time.time() + 60
while time.time() < end:
    time.sleep(0.05)
sys.exit(99)
