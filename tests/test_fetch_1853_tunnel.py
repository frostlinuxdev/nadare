# SPDX-License-Identifier: GPL-3.0-or-later
"""#1853: the proxy CONNECT that opens a tunnel is not the request, so a failure in it (or in
the TLS handshake after it) still counts as "before send" and a POST may be retried."""

from __future__ import annotations

import http.client
import socket
import threading

import pytest

from nadare.core import download


def _tcp_pair() -> tuple[socket.socket, socket.socket]:
    """A connected loopback TCP pair (http.client sets TCP options a socketpair lacks)."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        ours = socket.create_connection(server.getsockname(), timeout=5)
        theirs, _ = server.accept()
    return ours, theirs


def _conn(proxy_reply: bytes):
    state = {"tracked": True, "sent": False}
    cls = download._make_tracked_connection(http.client.HTTPConnection, state)
    conn = cls("proxy.invalid", 3128, timeout=5)
    conn.set_tunnel("origin.invalid", 443)
    ours, theirs = _tcp_pair()
    received = bytearray()

    def proxy():
        with theirs:
            theirs.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = theirs.recv(4096)
                if not chunk:
                    return
                data += chunk
            received.extend(data)
            theirs.sendall(proxy_reply)
            try:
                while chunk := theirs.recv(4096):
                    received.extend(chunk)
            except OSError:
                pass

    thread = threading.Thread(target=proxy, daemon=True)
    thread.start()
    conn._create_connection = lambda *a, **k: ours
    return conn, state, received, thread


def test_a_refused_connect_is_before_send():
    conn, state, received, thread = _conn(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
    with pytest.raises(OSError, match="502"):
        conn.request("POST", "/login", body=b"x=1")
    conn.close()
    thread.join(5)
    assert received.startswith(b"CONNECT origin.invalid:443")
    assert state["sent"] is False


def test_the_request_after_an_open_tunnel_is_sent():
    conn, state, received, thread = _conn(b"HTTP/1.1 200 Connection established\r\n\r\n")
    conn.request("POST", "/login", body=b"x=1")
    assert state["sent"] is True
    conn.close()
    thread.join(5)
    assert b"POST /login" in bytes(received)


def test_a_connect_through_send_without_a_tunnel_is_still_tracked():
    state = {"tracked": True, "sent": False}
    cls = download._make_tracked_connection(http.client.HTTPConnection, state)
    conn = cls("origin.invalid", 80, timeout=5)
    ours, theirs = _tcp_pair()
    conn._create_connection = lambda *a, **k: ours
    conn.request("GET", "/")
    assert state["sent"] is True
    conn.close()
    theirs.close()
