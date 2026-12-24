"""Try a TCP connection to each HOST:PORT given on the command line; print a JSON list of booleans.

usage: net_probe.py [--selfcheck] HOST:PORT ...
--selfcheck first proves loopback works inside this namespace (a private server and client) and
exits 3 if it does not, so a failing probe cannot be a broken Python.
"""
import json
import socket
import sys

args = sys.argv[1:]
if args and args[0] == "--selfcheck":
    args = args[1:]
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        socket.create_connection(srv.getsockname(), timeout=2).close()
    except OSError:
        sys.exit(3)
    srv.close()
out = []
for target in args:
    host, port = target.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), timeout=2).close()
        out.append(True)
    except OSError:
        out.append(False)
print(json.dumps(out))
