# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A one-shot WebSocket server on 127.0.0.1 that the browser reports back to.

Only a connection carrying this sign-in's random ``state`` is answered; its first text message
is handed to ``on_message`` and the server stops.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import socket
import struct
import threading
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

from ..core import netmarble

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
#: The browser's message is a short query string; anything bigger is not it.
MAX_MESSAGE = 64 * 1024
PATH = "/nadare"


class Loopback:
    address = "127.0.0.1"

    def __init__(self, state: str, on_message: Callable[[str], None]) -> None:
        self.state = netmarble.check_state(state)  # never an empty or guessable state
        self._on_message = on_message
        self._done = threading.Event()
        self._once = threading.Lock()
        self._sock = socket.socket()
        self._sock.bind((self.address, 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True, name="signin-ws")
        self._thread.start()

    @property
    def redirect_url(self) -> str:
        return f"ws://{self.address}:{self.port}{PATH}?state={self.state}"

    def wait(self, timeout: float) -> bool:
        return self._done.wait(timeout)

    def close(self) -> None:
        self._done.set()
        try:
            self._sock.close()
        except OSError:
            pass

    def _serve(self) -> None:
        while not self._done.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            # One thread per connection: an idle or slow one must not hold up the browser's.
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(20)
        try:
            message = self._one(conn)
        except (OSError, EOFError, ValueError, UnicodeDecodeError):
            message = None
        finally:
            conn.close()
        if message is None:
            return
        with self._once:
            if self._done.is_set():
                return  # one message per sign-in
            self._done.set()
        self._on_message(message)
        self.close()

    def _one(self, conn: socket.socket) -> str | None:
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = conn.recv(4096)
            if not chunk:
                raise EOFError
            head += chunk
            if len(head) > 16384:
                raise ValueError("request too large")
        lines = head.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
        parts = lines[0].split()
        if len(parts) < 2:
            raise ValueError("bad request line")
        url = urlsplit(parts[1])
        given = parse_qs(url.query, keep_blank_values=True).get("state", [""])
        headers = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        if (
            url.path != PATH
            or len(given) != 1
            or not hmac.compare_digest(given[0].encode(), self.state.encode())
        ):
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return None
        key = headers.get("sec-websocket-key", "")
        if not key:
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return None
        accept = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        conn.sendall(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        return self._read_text(conn)

    @staticmethod
    def _read_text(conn: socket.socket) -> str | None:
        def take(n: int) -> bytes:
            data = b""
            while len(data) < n:
                chunk = conn.recv(n - len(data))
                if not chunk:
                    raise EOFError
                data += chunk
            return data

        first, second = take(2)
        # Only a whole text frame, masked as every browser masks it (RFC 6455 5.1), is the
        # message: half of a split one or an unmasked one is not (#2004).
        if first & 0x0F != 1 or not first & 0x80 or not second & 0x80:
            return None
        size = second & 0x7F
        if size == 126:
            size = struct.unpack(">H", take(2))[0]
        elif size == 127:
            size = struct.unpack(">Q", take(8))[0]
        if size > MAX_MESSAGE:
            raise ValueError("message too large")
        mask = take(4)
        return bytes(b ^ mask[i % 4] for i, b in enumerate(take(size))).decode("utf-8")
