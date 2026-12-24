"""Send one line to 127.0.0.1:PORT and print the reply line, or the error name.

usage: relay_probe.py PORT
"""
import socket
import sys

try:
    sock = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5)
    sock.sendall(b"ping\n")
    data = b""
    while not data.endswith(b"\n"):
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    print(data.decode().strip() or "EMPTY")
except OSError as exc:
    print("ERR:" + type(exc).__name__)
