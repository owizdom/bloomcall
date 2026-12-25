"""Runs inside the bwrap network namespace (spec 0014): listen on 127.0.0.1:PORT, relay each
connection to a Unix socket, run the agent, pass SIGINT and SIGTERM to it and exit with its status.
Standard library only; started with python3 -I."""
import os, signal, socket, subprocess, sys, threading


def pump(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(conn, path):
    up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        up.connect(path)
    except OSError:
        conn.close()
        return
    threading.Thread(target=pump, args=(conn, up), daemon=True).start()
    pump(up, conn)
    conn.close(); up.close()


def relay_signal(proc, number):
    # The agent leads its own session, so its whole tree gets the signal.
    try:
        os.killpg(proc.pid, number)
    except OSError:
        try:
            proc.send_signal(number)
        except OSError:
            pass


def main():
    a = sys.argv[1:]
    port = int(a[a.index("--port") + 1]); path = a[a.index("--socket") + 1]
    argv = a[a.index("--", a.index("--socket")) + 1:]
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("127.0.0.1", port))
        srv.listen(32)
    except OSError as exc:
        # No listener means the agent can reach nothing, which fails closed.
        sys.stderr.write("netns_forward: cannot listen on port %d: %s\n" % (port, exc))
        srv.close()
    else:
        def loop():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                threading.Thread(target=handle, args=(c, path), daemon=True).start()
        threading.Thread(target=loop, daemon=True).start()
    child = []
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda n, f: relay_signal(child[0], n) if child else None)
    try:
        child.append(subprocess.Popen(argv, start_new_session=True))
    except OSError as exc:
        sys.stderr.write("netns_forward: %s\n" % exc)
        sys.exit(127)
    proc = child[0]
    while True:
        try:
            rc = proc.wait(); break
        except KeyboardInterrupt:
            pass
    srv.close()
    sys.exit(rc if rc >= 0 else 128 - rc)


main()
