"""Shared fixtures: a fake PJLink device speaking the protocol over a real loopback TCP socket."""

from __future__ import annotations

import contextlib
import hashlib
import socketserver
import threading

import pytest

SEED = "498e4a67"

# A healthy Class 2 projector with one lamp, as a plausible Epson would answer.
DEFAULT_RESPONSES: dict[str, str] = {
    "%1CLSS": "2",
    "%1POWR": "1",
    "%1ERST": "000010",  # filter warning
    "%1LAMP": "1234 1",
    "%2FILT": "567",
    "%1NAME": "Room 101",
    "%1INF1": "EPSON",
    "%1INF2": "EB-L520U",
    "%1INFO": "1.02",
}


class FakeProjector:
    """Programmable fake PJLink server.

    - ``responses`` maps ``%<class><CMD>`` to the value after ``=``; a missing key answers
      ``ERR1`` (undefined command), like a real device that doesn't implement a query.
    - ``raw`` maps the same key to a complete raw reply (without ``\\r``), for malformed answers.
    - ``password``: when set, the greeting asks for auth and the first command must carry the
      correct ``md5(seed + password)`` prefix, otherwise the device answers ``PJLINK ERRA``.
    - ``greeting`` overrides the greeting line entirely; ``greeting_bytes`` sends raw bytes
      instead (e.g. without a terminator); ``close_after_greeting`` hangs up right after it.
    - ``received`` records every command line the device got, auth prefix included.
    """

    def __init__(self) -> None:
        self.responses = dict(DEFAULT_RESPONSES)
        self.raw: dict[str, str] = {}
        self.password: str | None = None
        self.greeting: str | None = None
        self.greeting_bytes: bytes | None = None
        self.close_after_greeting = False
        self.received: list[str] = []
        self.connections = 0
        self.port = 0

    def commands(self) -> list[str]:
        """Received commands without auth prefix or `` ?`` suffix, e.g. ``%1POWR``."""
        return [line[line.index("%"):].split(" ")[0] for line in self.received]


def _handle(dev: FakeProjector, sock) -> None:
    dev.connections += 1
    if dev.greeting_bytes is not None:
        sock.sendall(dev.greeting_bytes)
    elif dev.greeting is not None:
        sock.sendall(dev.greeting.encode() + b"\r")
    elif dev.password is not None:
        sock.sendall(f"PJLINK 1 {SEED}\r".encode())
    else:
        sock.sendall(b"PJLINK 0\r")
    if dev.close_after_greeting:
        return

    buf = b""
    first = True
    while True:
        while b"\r" not in buf:
            chunk = sock.recv(1024)
            if not chunk:
                return
            buf += chunk
        raw_line, buf = buf.split(b"\r", 1)
        line = raw_line.decode()
        dev.received.append(line)

        if first and dev.password is not None:
            expected = hashlib.md5((SEED + dev.password).encode()).hexdigest()  # noqa: S324
            if not line.startswith(expected):
                sock.sendall(b"PJLINK ERRA\r")
                return
            line = line[len(expected):]
        first = False

        key = line.split(" ")[0]
        reply = dev.raw[key] if key in dev.raw else f"{key}={dev.responses.get(key, 'ERR1')}"
        sock.sendall(reply.encode() + b"\r")


@pytest.fixture
def projector():
    dev = FakeProjector()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            with contextlib.suppress(OSError):
                _handle(dev, self.request)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = Server(("127.0.0.1", 0), Handler)
    dev.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        yield dev
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
