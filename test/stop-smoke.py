#!/usr/bin/env python3
"""End-to-end checks of what clients get when a server is told to stop.

Each case starts test/smoke-server.carp on a port of its own, with one process or
with workers. The cases run in parallel.
"""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8457
BINARY = sys.argv[2] if len(sys.argv) > 2 else "./out/smoke-server"
WORKERS = 3
QUEUE = 129 if sys.platform == "linux" else 5  # on Linux, a full listen queue
TIMEOUT = 15.0
LIMIT = 8  # the default of App.stop-timeout
SOON = 6.0  # well before that limit, also on a slow machine
BIG = b"x" * 16000000
OK = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
BUSY = OK.replace(b"/ok", b"/busy")  # takes a second
UPGRADE = (
    b"GET /ws/bye HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
    b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")


class Failure(Exception):
    pass


def want(what, expected, got):
    if expected != got:
        raise Failure("%s: expected %r, got %r" % (what, expected, got))


def wait_for(what, check, seconds=TIMEOUT):
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise Failure("%s: not within %d seconds" % (what, seconds))
        time.sleep(0.05)


def pgrep(*args):
    run = subprocess.run(("pgrep",) + args + ("smoke-server",),
                         stdout=subprocess.PIPE)
    return [int(pid) for pid in run.stdout.split()]


class Client:
    def __init__(self, port, data=b""):
        self.sock = socket.socket()
        # small, so that a large answer can't hide in the buffers
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        self.sock.settimeout(TIMEOUT)
        self.sock.connect((HOST, port))
        self.send = self.sock.sendall
        self.send(data)
        self.buf = b""

    def take(self, n):
        chunks, size = [self.buf], len(self.buf)
        while size < n:
            chunks.append(self.sock.recv(65536))
            size += len(chunks[-1])
            if not chunks[-1]:
                raise Failure("cut after %d of %d bytes" % (size, n))
        data = b"".join(chunks)
        self.buf = data[n:]
        return data[:n]

    def head(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            head += self.take(1)
        return head.decode().lower().split("\r\n")

    def answer(self, body):
        """Reads one answer; true if it says `Connection: close`."""
        head = self.head()
        want("status", "http/1.1 200 ok", head[0])
        if self.take(len(body)) != body:
            raise Failure("a wrong body")
        return "connection: close" in head

    def last_answer(self, body):
        want("Connection: close", True, self.answer(body))
        self.ends()

    def ends(self):
        want("the end", b"", self.buf + self.sock.recv(65536))
        self.sock.close()


class Server:
    def __init__(self, port, path, workers=1, limit=LIMIT):
        self.port, self.err = port, tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [BINARY, str(port), str(workers), str(limit), path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=self.err, start_new_session=True)
        self.pid = self.proc.pid
        if workers > 1:
            wait_for("all workers", lambda: len(self.workers()) == workers)
            time.sleep(0.3)  # until all of them listen
        wait_for("an answer", self.answers)

    def workers(self):
        return pgrep("-P", str(self.pid))

    def get(self, path):
        return Client(self.port, OK.replace(b"/ok", path))

    def answers(self):
        """Returns once the server has closed the connection, too."""
        try:
            client = self.get(b"/ok")
            client.answer(b"ok")
            client.sock.shutdown(socket.SHUT_WR)
            client.ends()
            return True
        except OSError:
            return False

    def refuses(self):
        try:
            Client(self.port).sock.close()
        except OSError as e:
            return isinstance(e, ConnectionRefusedError)

    def sending(self, path):
        """A client that has got only the first bytes of a large answer."""
        client = self.get(path)
        client.buf = client.take(1) + client.buf
        return client

    def stop(self, sig=signal.SIGTERM, send=os.kill):
        self.stopped = time.monotonic()
        send(self.pid, sig)

    def ended(self, within=SOON, code=0, says=()):
        try:
            got = self.proc.wait(within)
        except subprocess.TimeoutExpired:
            raise Failure("still running after %d seconds" % within)
        want("exit code", code, got)
        want("processes left", [], pgrep("-g", str(self.pid)))
        if says is not None:
            want("messages", list(says),
                 os.pread(self.err.fileno(), 1 << 20, 0).decode().splitlines())

    def kill(self):
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except OSError:
            pass
        self.proc.wait()


def slow_reader(path, workers, sig=signal.SIGTERM, send=os.kill):
    def case(start):
        server = start(workers)
        client = server.sending(path)
        server.stop(sig, send)
        time.sleep(1)
        client.answer(BIG)
        client.sock.close()
        # a worker that hears it before the parent is reported as ended
        server.ended(TIMEOUT, says=() if send is os.kill else None)

    return case


def workers_first(pid, sig):
    """So the worker that is still sending gets the signal twice."""
    for worker in pgrep("-P", str(pid)):
        os.kill(worker, sig)
    time.sleep(0.5)
    os.kill(pid, sig)


def undelivered(start):
    """In a container, what the kernel holds is lost when the server ends."""
    server = start()
    client = server.get(b"/half-a-megabyte")
    time.sleep(0.5)
    server.stop()
    time.sleep(3)
    if sys.platform == "linux":  # elsewhere web can't tell
        want("exit code before the client has read", None, server.proc.poll())
    client.answer(b"x" * 500000)
    client.sock.close()
    server.ended()


def half_a_request(start):
    server = start()
    client = Client(server.port, OK[:20])
    time.sleep(0.2)
    server.stop()
    time.sleep(2.5)  # longer than a connection without a request may be quiet
    client.send(OK[20:])
    client.last_answer(b"ok")
    server.ended()


def three_tries(case):
    """For a client that must not pause for a second, not even by accident."""

    def run(start):
        for left in (2, 1, 0):
            try:
                return case(start)
            except (Failure, OSError):
                if not left:
                    raise

    return run


@three_tries
def series(start):
    server = start()
    client = server.get(b"/ok")
    threading.Timer(0.5, server.stop).start()
    deadline = time.monotonic() + SOON
    while not client.answer(b"ok"):
        if time.monotonic() > deadline:
            raise Failure("no answer says Connection: close")
        time.sleep(0.05)
        client.send(OK)
    client.ends()
    server.ended()


@three_tries
def new_connection(start):
    server = start()
    client = Client(server.port)
    time.sleep(0.1)
    server.stop()
    time.sleep(0.3)
    client.send(OK)
    client.last_answer(b"ok")
    server.ended()


def waiting(start):
    server = start()
    busy = server.get(b"/busy-for-4")
    time.sleep(0.2)
    clients = [server.get(b"/ok") for _ in range(QUEUE)]
    server.stop()
    busy.last_answer(b"done")
    for client in clients:
        client.last_answer(b"ok")
    server.ended()


def pipelined(start):
    """The server says close after /busy, so it must not run the next handler."""
    server = start()
    client = Client(server.port, b"".join(
        OK.replace(b"/ok", path) for path in (b"/busy", b"/exit")))
    time.sleep(0.2)
    client.send(OK)
    server.stop()
    client.last_answer(b"done")
    server.ended()


def idle(workers):
    def case(start):
        server = start(workers)
        clients = [server.get(b"/ok") for _ in range(10)]
        for client in clients:
            want("Connection: close", False, client.answer(b"ok"))
        time.sleep(2.5)
        server.stop()
        for client in clients:
            client.ends()
        server.ended()

    return case


def quiet_clients(start, limit=LIMIT):
    server = start(limit=limit)
    clients = [server.get(b"/ok") for _ in range(12)]
    for client in clients:
        client.answer(b"ok")
    time.sleep(2.5)
    return server, clients


@three_tries
def quiet_during_a_handler(start):
    """What web has found quiet must not stay open while another handler runs."""
    server, clients = quiet_clients(start)
    # web looks at some of the others before it finds the request of the last one
    busy = [clients.pop(i) for i in (11, 10, 5)]
    for client, pause in zip(busy, (0.3, 0.9, 0.9)):
        client.send(BUSY)
        time.sleep(pause)
        if client is busy[0]:
            server.stop()
            time.sleep(0.3)
    still_open = []
    for client in clients:
        client.sock.setblocking(False)
        try:
            client.ends()  # closed before it asks, so it knows
        except BlockingIOError:
            client.sock.settimeout(TIMEOUT)
            client.send(OK)
            still_open.append(client)
    for client in busy:
        client.last_answer(b"done")
    for client in still_open:
        client.last_answer(b"ok")
    server.ended()


def event_stream(start):
    server = start()
    client = server.get(b"/bye")
    client.head()
    want("event", b"data: ready\n\n", client.take(13))
    server.stop()
    got = client.take(3)
    while got == b":\n\n":
        got = client.take(3)
    want("the last event", b"data: bye\n\n", got + client.take(8))
    client.ends()
    server.ended()


def long_event(start):
    server = start()
    client = server.get(b"/long")
    client.head()
    server.stop()
    time.sleep(1)
    event = b"data: %s\n\n" % BIG[:8000000]
    want("the whole event", True, client.take(len(event)) == event)
    want("the last event", b"data: bye\n\n", client.take(11))
    client.ends()
    server.ended(TIMEOUT)


def websocket(quiet):
    def case(start):
        server = start(limit=5)  # the time before the stop doesn't count
        client = Client(server.port, UPGRADE)
        want("status", "http/1.1 101 switching protocols", client.head()[0])
        client.send(b"\x81\x82\0\0\0\0hi")
        want("messages", b"\x81\x05ready\x81\x02hi", client.take(11))
        time.sleep(quiet)
        server.stop()
        want("the last message", b"\x81\x03bye", client.take(5))
        want("Close frame with code 1001", b"\x88\x02\x03\xe9", client.take(4))
        for data in b"", b"\x81\x82\0\0\0\0hi\x89\x80\0\0\0\0":
            client.send(data)
            time.sleep(0.4)
            want("exit code before the reply", None, server.proc.poll())
        client.send(b"\x88\x82\0\0\0\0\x03\xe9")
        # less than it waits for a client without a reply
        server.ended(3, says=["bye"])
        client.ends()

    return case


def websocket_closed_first(start):
    """What a client sends after its own Close doesn't keep the server."""
    server = start()
    client = Client(server.port, UPGRADE)
    client.head()
    client.send(b"\x81\x84\0\0\0\0busy")
    time.sleep(0.3)
    server.stop()
    client.send(b"\x88\x82\0\0\0\0\x03\xe8")
    messages = b"\x81\x05ready\x81\x04busy\x81\x03bye\x88\x02\x03\xe8"
    want("messages", messages, client.take(len(messages)))
    client.send(b"\x81\x82\0\0\0\0hi")
    server.ended(3, says=["bye"])
    client.sock.close()


def limit(workers, seconds):
    def case(start):
        server = start(workers, limit=seconds)
        client = server.sending(b"/big")
        server.stop()
        server.ended(says=["Connections cut at the stop: 1"])
        if time.monotonic() - server.stopped < seconds:
            raise Failure("ended before the limit")
        client.sock.close()

    return case


def limit_requests_waiting(start):
    """The limit is checked before each handler, not only after all of them."""
    server, clients = quiet_clients(start, limit=1)
    for client in clients:
        client.send(BUSY)
    time.sleep(1.5)  # so that one turn of the loop has all but the first
    server.stop()
    server.ended(says=["Connections cut at the stop: 12"])


@three_tries
def limit_requests_at_the_last_look(start):
    """The same for requests that web finds when it wants to close."""
    server, clients = quiet_clients(start, limit=1)
    clients[0].send(BUSY)
    time.sleep(0.2)
    server.stop()
    clients[1].send(BUSY)
    time.sleep(1.2)  # until the handler of the second runs
    for client in clients[2:]:
        client.send(BUSY)
    server.ended(says=["Connections cut at the stop: 12"])


def limit_messages_waiting(start):
    """The same for the messages of a WebSocket, which arrive all at once."""
    server = start(limit=1)
    client = Client(server.port, UPGRADE)
    client.head()
    client.send(b"\x81\x84\0\0\0\0busy" * 9)
    time.sleep(0.5)
    server.stop()
    server.ended(says=["Connections cut at the stop: 1", "bye"])
    want("Close after the limit", False, b"bye" in client.sock.recv(65536))
    client.sock.close()


def limit_from_the_signal(start):
    """The handler that runs at the signal doesn't push the limit back."""
    server = start(limit=5)
    client = Client(server.port, OK[:20])
    busy = server.get(b"/busy-for-4")
    time.sleep(0.5)
    server.stop()
    busy.last_answer(b"done")
    server.ended(3, says=["Connections cut at the stop: 1"])
    client.sock.close()


def stopped_by_the_app(start):
    """The limit holds without a signal, and the next server has its own."""
    server = start(limit=2)
    reader = server.sending(b"/big")
    client = Client(server.port, UPGRADE)
    client.head()
    client.send(b"\x81\x85\0\0\0\0again\x81\x82\0\0\0\0hi")
    messages = b"\x81\x05ready\x81\x05again\x81\x02hi\x81\x03bye\x88\x02\x03\xe9"
    want("messages", messages, client.take(len(messages)))
    client.sock.close()
    wait_for("the next server", server.answers)
    client = Client(server.port, OK[:20])
    time.sleep(0.2)
    server.stop()
    time.sleep(0.3)
    client.send(OK[20:])
    client.last_answer(b"ok")
    server.ended(says=["bye", "Connections cut at the stop: 1"])
    reader.sock.close()


def second_signal(path, workers, sig=signal.SIGTERM):
    def case(start):
        server = start(workers)
        client = server.get(path)
        time.sleep(0.5)
        server.stop(sig)
        time.sleep(0.5)
        want("exit code after one signal", None, server.proc.poll())

        def ended():
            os.kill(server.pid, sig)
            return server.proc.poll() is not None

        wait_for("the end after a second signal", ended, LIMIT - 3)
        server.ended(code=0 if workers > 1 else -sig)
        client.sock.close()

    return case


def refused(workers):
    def case(start):
        server = start(workers)
        client = server.sending(b"/big")
        server.stop()
        wait_for("a refused connection", server.refuses, LIMIT - 3)
        client.answer(BIG)
        client.sock.close()
        server.ended(TIMEOUT)

    return case


def interrupted(start):
    server = start()
    client = server.sending(b"/big")
    for sig in (signal.SIGFPE, signal.SIGSTOP, signal.SIGCONT):
        time.sleep(0.3)
        os.kill(server.pid, sig)
    time.sleep(0.3)
    server.get(b"/ok").answer(b"ok")
    server.stop()
    time.sleep(0.3)
    os.kill(server.pid, signal.SIGFPE)
    client.answer(BIG)
    client.sock.close()
    server.ended(TIMEOUT)


CASES = [
    ("a text to a slow reader", slow_reader(b"/big", 1)),
    ("a text to a slow reader, workers", slow_reader(b"/big", WORKERS)),
    ("a file to a slow reader", slow_reader(b"/file", 1)),
    ("a file to a slow reader, workers", slow_reader(b"/file", WORKERS)),
    ("SIGINT to the whole group",
     slow_reader(b"/big", WORKERS, signal.SIGINT, os.killpg)),
    ("SIGTERM to the workers, then to the parent",
     slow_reader(b"/file", WORKERS, signal.SIGTERM, workers_first)),
    ("an answer that the kernel still holds", undelivered),
    ("half a request", half_a_request),
    ("a series of requests", series),
    ("a new connection without a request", new_connection),
    ("connections that wait for a handler", waiting),
    ("pipelined requests", pipelined),
    ("idle connections", idle(1)),
    ("idle connections, workers", idle(WORKERS)),
    ("quiet connections while a handler runs", quiet_during_a_handler),
    ("an event stream", event_stream),
    ("a long event to a slow reader", long_event),
    ("a WebSocket", websocket(0)),
    ("a WebSocket, quiet for 6 seconds", websocket(6)),
    ("a WebSocket that the client closes", websocket_closed_first),
    ("a limit of 1 second", limit(1, 1)),
    ("a limit of 1 second, workers", limit(WORKERS, 1)),
    ("a limit of 0", limit(1, 0)),
    ("a limit, requests waiting", limit_requests_waiting),
    ("a limit, requests at the last look", limit_requests_at_the_last_look),
    ("a limit, messages waiting", limit_messages_waiting),
    ("a limit, a handler running", limit_from_the_signal),
    ("a stop by the app, then a second server", stopped_by_the_app),
    ("a second SIGTERM", second_signal(b"/big", 1)),
    ("a second SIGINT, workers", second_signal(b"/big", WORKERS, signal.SIGINT)),
    ("a second signal, a handler never returns", second_signal(b"/hang", 1)),
    ("a second signal, a handler never returns, workers",
     second_signal(b"/hang", WORKERS)),
    ("new connections", refused(1)),
    ("new connections, workers", refused(WORKERS)),
    ("interrupted waits", interrupted),
]


def main():
    results = {}

    def run(port, path, label, case):
        servers = []

        def start(workers=1, limit=LIMIT):
            for server in servers:
                server.kill()
            servers.append(Server(port, path, workers, limit))
            return servers[-1]

        try:
            case(start)
            results[label] = None
        except (Failure, OSError) as e:
            results[label] = "%s: %s" % (type(e).__name__, e)
        finally:
            for server in servers:
                server.kill()

    with tempfile.NamedTemporaryFile() as file:
        file.write(BIG)
        file.flush()
        threads = [threading.Thread(target=run, args=(PORT + i, file.name) + case)
                   for i, case in enumerate(CASES)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    for label, _ in CASES:
        error = results.get(label, "no result")
        print("stop: %s: %s" % (label, "FAIL: %s" % error if error else "ok"))
    return 1 if len(results) < len(CASES) or any(results.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
