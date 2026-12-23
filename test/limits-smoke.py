#!/usr/bin/env python3
"""End-to-end checks of the request size limits against test/smoke-server.carp.

Every refused request has to be answered, and the answer has to be readable by
a client that keeps sending. The cases run in parallel; the slowest one waits
for the server to give up on a client that never closes.
"""

import socket
import sys
import threading
import time

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8437
MIB = 1048576
# the server drops a silent client after 5 seconds, and has to answer and end
# its side of the connection well before that
TIMEOUT = 4.0
LINGER = 8.0


class Failure(Exception):
    pass


def connect():
    return socket.create_connection((HOST, PORT), timeout=TIMEOUT)


def post(*fields):
    head = ("POST /echo HTTP/1.1", "Host: x") + fields
    return "\r\n".join(head).encode() + b"\r\n\r\n"


def read_to_eof(sock):
    buf = b""
    while True:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            raise Failure("no EOF after %r" % buf[:60])
        if not data:
            return buf
        buf += data


def expect(sock, want):
    buf = read_to_eof(sock)
    if [int(r[:3]) for r in buf.split(b"HTTP/1.1 ")[1:]] != want:
        raise Failure("expected %r, got %r" % (want, buf[:200]))
    if b"\r\nConnection: close\r\n" not in buf:
        raise Failure("no Connection: close in %r" % buf[:200])


def refused(payload, *want):
    """Sends all of `payload` before reading, however early the answer comes."""

    def run():
        with connect() as sock:
            sock.sendall(payload)
            expect(sock, list(want))

    return run


def never_closes():
    with connect() as sock:
        sock.sendall(post("Content-Length: %d" % (2 * MIB)))
        expect(sock, [413])
        time.sleep(LINGER)
        try:
            for _ in range(3):
                sock.sendall(b"x")
                time.sleep(0.25)
        except OSError:
            return
        raise Failure("still connected %.0f seconds after the 413" % LINGER)


CHUNK = b"8000\r\n" + b"a" * 32768 + b"\r\n"
FIELDS = b"".join(b"X-%d: %s\r\n" % (i, b"v" * 1000) for i in range(100))

CASES = [
    ("a 2 MiB upload",
     refused(post("Content-Length: %d" % (2 * MIB)) + b"a" * (2 * MIB), 413)),
    ("a 3 GB upload, before its body",
     refused(post("Content-Length: 3000000000"), 413)),
    ("a 2 MiB upload that expects a 100",
     refused(post("Expect: 100-continue", "Content-Length: %d" % (2 * MIB)), 413)),
    ("a 2 MiB chunked upload",
     refused(post("Transfer-Encoding: chunked") + CHUNK * 64 + b"0\r\n\r\n", 413)),
    ("a 2 GB chunk, before its data",
     refused(post("Transfer-Encoding: chunked") + b"7fffffff\r\n", 413)),
    ("100 KB of headers",
     refused(b"GET /ok HTTP/1.1\r\nHost: x\r\n" + FIELDS + b"\r\n", 431)),
    ("a 20 KB request line",
     refused(b"GET /" + b"a" * 20000 + b" HTTP/1.1\r\nHost: x\r\n\r\n", 414)),
    ("malformed framing before a 500 KB body",
     refused(post("Content-Length: abc") + b"a" * 500000, 400)),
    ("a GET, then a 2 MiB upload",
     refused(b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
             + post("Content-Length: %d" % (2 * MIB)) + b"a" * (2 * MIB), 200, 413)),
    ("a client that never closes is dropped", never_closes),
]


def main():
    results = {}

    def run(label, case):
        try:
            case()
            results[label] = None
        except (Failure, OSError) as e:
            results[label] = "%s: %s" % (type(e).__name__, e)

    threads = [threading.Thread(target=run, args=c) for c in CASES]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for label, _ in CASES:
        error = results[label]
        print("limits: %s: %s" % (label, "FAIL: %s" % error if error else "ok"))
    return 1 if any(results.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
