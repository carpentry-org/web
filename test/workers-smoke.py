#!/usr/bin/env python3
"""End-to-end checks of `App.serve-with-workers`: signals and workers that end.

Each case starts test/smoke-server.carp with three workers on a port of its own.
The cases run in parallel.
"""

import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8438
BINARY = sys.argv[2] if len(sys.argv) > 2 else "./out/smoke-server"
WORKERS = 3
TIMEOUT = 12.0
REPLACED = re.compile(r"Worker \d \(pid (\d+)\) (.*), replaced by pid (\d+)")
# launchers, which the server then replaces
IGNORE_SIGCHLD = (
    sys.executable, "-c", "import os, signal, sys;"
    "signal.signal(signal.SIGCHLD, signal.SIG_IGN);"
    "os.execv(sys.argv[1], sys.argv[1:])")
START_ANOTHER_CHILD = ("sh", "-c", 'sleep 60 & exec "$0" "$@"')


class Failure(Exception):
    pass


def wait_for(what, check):
    deadline = time.monotonic() + TIMEOUT
    while not check():
        if time.monotonic() > deadline:
            raise Failure("%s: not within %d seconds" % (what, TIMEOUT))
        time.sleep(0.1)


def pgrep(*args):
    run = subprocess.run(("pgrep",) + args, stdout=subprocess.PIPE)
    return {int(pid) for pid in run.stdout.split()}


def end(pid, sig):
    """Repeats `sig` until the process is gone."""

    def gone():
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True

    wait_for("the end of pid %d" % pid, gone)


class Server:
    def __init__(self, port, launcher):
        self.url = "http://%s:%d" % (HOST, port)
        self.out, self.err = tempfile.TemporaryFile(), tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            launcher + (BINARY, str(port)), stdin=subprocess.DEVNULL,
            stdout=self.out, stderr=self.err, start_new_session=True)
        self.pid = self.proc.pid

    def lines(self, stream):
        return os.pread(stream.fileno(), 1 << 20, 0).decode().splitlines()

    def children(self, name="smoke-server"):
        return pgrep("-P", str(self.pid), name)

    def answers(self, path="/ok"):
        try:
            with urllib.request.urlopen(self.url + path, timeout=TIMEOUT) as response:
                return response.read() == b"ok"
        except OSError:
            return False

    def up(self):
        """The pids of the workers, once all of them run and one answers."""
        wait_for("all workers", lambda: len(self.children()) == WORKERS)
        wait_for("an answer", self.answers)
        return self.children()

    def replacement(self, count):
        """The old pid, how it ended, and the new pid of the `count`th one."""

        def found():
            return [m.groups() for m in map(REPLACED.match, self.lines(self.err)) if m]

        wait_for("replacement %d" % count, lambda: len(found()) >= count)
        old, how, new = found()[count - 1]
        return int(old), how, int(new)

    def ended(self):
        try:
            code = self.proc.wait(TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Failure("still running after %d seconds" % TIMEOUT)
        left = pgrep("-g", str(self.pid), "smoke-server")
        if code != 0 or left:
            raise Failure("exit code %d, %d workers left" % (code, len(left)))

    def stop(self, sig=signal.SIGTERM, send=os.kill):
        send(self.pid, sig)
        self.ended()
        if self.lines(self.out).count("with workers") != 1:
            raise Failure("the line buffered before the start isn't there once")


def stops(sig, send):
    def run(server):
        server.up()
        server.stop(sig, send)
        # in a group, a worker may end before the parent gets its signal
        if send is os.kill and server.lines(server.err):
            raise Failure("messages on stderr")

    return run


def replaced(sig, how):
    def run(server):
        before = victims = server.up()
        if sig:
            victims = {min(before)}
            end(min(before), sig)
        else:
            server.answers("/exit")
        old, reported, new = server.replacement(1)
        if old not in victims or reported != how:
            raise Failure("wrong message")
        if server.up() != before - {old} | {new}:
            raise Failure("%r became %r" % (before, server.children()))
        server.stop()

    return run


def crash_loop(server):
    victim, start = min(server.up()), time.monotonic()
    for count in range(1, 5):
        end(victim, signal.SIGKILL)
        victim = server.replacement(count)[2]
    if time.monotonic() - start < 2.5:
        raise Failure("4 replacements in less than 2.5 seconds")
    server.up()
    server.stop()


def all_killed_at_once(server):
    # three pauses take 3 seconds in every try, a slow machine only in some
    for count in range(WORKERS, 4 * WORKERS, WORKERS):
        before = server.up()
        time.sleep(1.1)  # old enough to be replaced without a pause
        start = time.monotonic()
        for pid in before:
            os.kill(pid, signal.SIGKILL)
        server.replacement(count)
        if time.monotonic() - start < 2.5:
            break
    else:
        raise Failure("always a pause for workers older than a second")
    spawned = server.lines(server.out)
    for line in server.lines(server.err)[:WORKERS]:
        if line.replace("Worker", "Spawned worker").split(" was ")[0] not in spawned:
            raise Failure("not the number it was spawned with: " + line)
    server.up()
    server.stop()


def another_child_ends(server):
    before = server.up()
    wait_for("the other child", lambda: server.children("sleep"))
    end(min(server.children("sleep")), signal.SIGKILL)
    if server.up() != before or server.lines(server.err):
        raise Failure("%r became %r" % (before, server.children()))
    server.stop()


def port_taken(server):
    server.ended()
    errors = server.lines(server.err)
    if len(errors) != 1 or not errors[0].startswith("Failed to bind: "):
        raise Failure("not one message")


CASES = [
    ("SIGTERM to the parent", stops(signal.SIGTERM, os.kill)),
    ("SIGINT to the parent", stops(signal.SIGINT, os.kill)),
    ("SIGTERM to the whole group", stops(signal.SIGTERM, os.killpg)),
    ("a killed worker", replaced(signal.SIGKILL, "was killed by signal 9")),
    ("a killed worker, SIGCHLD ignored at the start",
     replaced(signal.SIGKILL, "was killed by signal 9"), IGNORE_SIGCHLD),
    ("a worker that ends by itself",
     replaced(None, "exited with status 1")),
    ("a new worker killed again and again", crash_loop),
    ("all workers killed at once", all_killed_at_once),
    ("a child that isn't a worker", another_child_ends, START_ANOTHER_CHILD),
    ("a port that is taken", port_taken),
]


def main():
    results = {}

    def run(port, label, case, launcher=()):
        with socket.socket() as sock:
            if case is port_taken:
                sock.bind((HOST, port))
            server = Server(port, launcher)
            try:
                case(server)
                results[label] = None
            except (Failure, OSError) as e:
                results[label] = "%s: %s\n  stdout: %r\n  stderr: %r" % (
                    type(e).__name__, e, server.lines(server.out),
                    server.lines(server.err))
            finally:
                try:
                    os.killpg(server.pid, signal.SIGKILL)
                except OSError:
                    pass
                server.proc.wait()

    threads = [threading.Thread(target=run, args=(PORT + i,) + case)
               for i, case in enumerate(CASES)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for label, *_ in CASES:
        error = results.get(label, "no result")
        print("workers: %s: %s" % (label, "FAIL: %s" % error if error else "ok"))
    return 1 if len(results) < len(CASES) or any(results.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
