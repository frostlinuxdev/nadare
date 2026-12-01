# SPDX-License-Identifier: GPL-3.0-or-later
"""The one-click sign-in window: the parts that need no web engine."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct

import pytest
from _backend_helpers import make_jwt

from nadare.core import netmarble as nm
from nadare.signin import bridge, loopback

STATE = "STATEstate123456"
PAGE = "https://members.netmarble.com/auth/signin"


def ws_send(
    port: int, path: str, payload: str, *, masked: bool = True, final: bool = True, more: str = ""
) -> bytes:
    """A minimal browser-like WebSocket client: handshake, one text frame (``final=False``:
    the first of two, ``more`` the continuation); returns the reply."""
    key = base64.b64encode(os.urandom(16)).decode()
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(
        (
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = s.recv(4096)
        if not chunk:
            break
        head += chunk
    if head.startswith(b"HTTP/1.1 101"):
        data = payload.encode()
        mask = os.urandom(4) if masked else b""
        n = len(data)
        hdr = bytes([0x81 if final else 0x01])
        bit = 0x80 if masked else 0
        if n < 126:
            hdr += bytes([bit | n])
        elif n < 65536:
            hdr += bytes([bit | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([bit | 127]) + struct.pack(">Q", n)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(data)) if masked else data
        s.sendall(hdr + mask + body)
        if more:
            rest = more.encode()
            cont = bytes(b ^ mask[i % 4] for i, b in enumerate(rest)) if masked else rest
            try:
                s.sendall(bytes([0x80, (0x80 if masked else 0) | len(rest)]) + mask + cont)
            except (ConnectionResetError, BrokenPipeError):
                pass  # the server already refused the first half and closed: that is the point
    s.close()
    return head


def test_the_loopback_takes_one_message_with_the_right_state():
    got: list[str] = []
    server = loopback.Loopback(STATE, got.append)
    try:
        assert ws_send(server.port, "/nadare?state=wrongSTATE12345", "x").startswith(
            b"HTTP/1.1 403"
        )
        long = "?resultCode=0&idToken=" + "a" * 300  # needs the 16-bit length form
        head = ws_send(server.port, f"/nadare?state={STATE}", long)
        assert head.startswith(b"HTTP/1.1 101")
        assert server.wait(5) and got == [long]
    finally:
        server.close()


@pytest.mark.parametrize(
    "frame",
    [
        {"masked": False},  # a browser always masks (RFC 6455 5.1)
        {"final": False, "more": "-rest"},  # half a message is not the message (#2004 F4)
    ],
)
def test_the_loopback_refuses_a_frame_no_browser_sends(frame):
    got: list[str] = []
    server = loopback.Loopback(STATE, got.append)
    try:
        assert ws_send(server.port, f"/nadare?state={STATE}", "?part", **frame).startswith(
            b"HTTP/1.1 101"
        )
        assert not server.wait(0.3) and got == []
        # and the real message after it still gets through
        ws_send(server.port, f"/nadare?state={STATE}", "?whole")
        assert server.wait(5) and got == ["?whole"]
    finally:
        server.close()


def test_the_loopback_ignores_a_request_without_a_websocket_key():
    got: list[str] = []
    server = loopback.Loopback(STATE, got.append)
    try:
        s = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        s.sendall(f"GET /nadare?state={STATE} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        assert s.recv(100).startswith(b"HTTP/1.1 400")
        s.close()
        assert not server.wait(0.2) and got == []
    finally:
        server.close()


def test_the_loopback_listens_on_localhost_only():
    server = loopback.Loopback(STATE, lambda m: None)
    try:
        assert server.address == "127.0.0.1"
        assert server.redirect_url == f"ws://127.0.0.1:{server.port}/nadare?state={STATE}"
    finally:
        server.close()


# ---- what the page asks for ------------------------------------------------------------------
def test_the_page_asking_for_the_social_sign_in_opens_the_browser_with_our_return():
    action = bridge.decide(
        json.dumps(
            ["sendToHost", "openSnsLoginToLauncher", ["https://members.netmarble.com/sns?x=1"]]
        ),
        return_url="ws://127.0.0.1:5/nadare?state=S",
        page_url=PAGE,
    )
    assert action.kind == "open_browser"
    assert action.url.startswith("https://members.netmarble.com/sns?x=1&redirectUrl=ws%3A%2F%2F")


@pytest.mark.parametrize(
    "target",
    ["http://members.netmarble.com/x", "https://evil.example/x", "file:///etc/passwd", 5],
)
def test_the_page_cannot_make_the_helper_open_anything_else(target):
    action = bridge.decide(
        json.dumps(["sendToHost", "openPopToLauncher", [target]]),
        return_url="ws://x",
        page_url=PAGE,
    )
    assert action.kind == "ignore"


def test_a_token_handed_back_by_the_page_is_taken():
    token = make_jwt()
    action = bridge.decide(
        json.dumps(["sendToHost", "callbackLauncher", [f"accessToken={token}&x=1"]]),
        return_url="ws://x",
        page_url=PAGE,
    )
    assert action.kind == "token" and action.token == token


def test_junk_from_the_page_is_ignored():
    for raw in ("not json", "[]", json.dumps({"a": 1}), json.dumps(["send", "other", []])):
        assert bridge.decide(raw, return_url="ws://x", page_url=PAGE).kind == "ignore"


def test_the_landing_page_carries_the_token():
    token = make_jwt()
    url = f"{nm.PASTE_LANDING}?state={STATE}&accessToken={token}"
    assert bridge.landing_token(url, STATE) == token
    assert bridge.landing_token("https://members.netmarble.com/auth?x=1", STATE) is None
    other = f"{nm.PASTE_LANDING}?state=other12345678&accessToken={token}"
    assert bridge.landing_token(other, STATE) is None


def test_the_launcher_sign_in_address():
    url = nm.launcher_auth_url("0123456789abcdef", "en", state=STATE)
    assert "webViewType=launcher" in url and "webViewType=web" not in url
    assert url.startswith("https://members.netmarble.com/auth?")
