# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The monitor watches the proxy downloads use; a wrong proxy is named (#2681, #2682)."""

from __future__ import annotations

import socket
import threading

import pytest

from nadare.core import connection_monitor as cm
from nadare.core import download


@pytest.fixture(autouse=True)
def _no_proxy_settings(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def dialled(monkeypatch):
    seen = []

    def connect(address, timeout=None):
        seen.append(address)
        raise OSError("not in a test")

    monkeypatch.setattr(cm.socket, "create_connection", connect)
    return seen


def test_all_proxy_alone_does_not_move_the_probe(monkeypatch, dialled):
    """Downloads do not use ALL_PROXY, so a stopped proxy there must not pause them."""
    monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:7891")
    cm.probe_host("cdn.example", 443)
    assert dialled == [("cdn.example", 443)]


def test_a_plain_http_download_is_probed_through_the_http_proxy(monkeypatch, dialled):
    monkeypatch.setenv("http_proxy", "http://proxy.lan:3128")
    cm.probe_host("cdn.example", 80)
    cm.probe_host("cdn.example", 443)
    assert dialled == [("proxy.lan", 3128), ("cdn.example", 443)]


@pytest.fixture
def socks_port():
    """A SOCKS proxy: it answers an HTTP request with its own refusal bytes."""
    server = socket.create_server(("127.0.0.1", 0))

    def run():
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            with client:
                client.recv(4096)
                client.sendall(b"\x05\xff")

    threading.Thread(target=run, daemon=True).start()
    yield server.getsockname()[1]
    server.close()


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_a_socks_proxy_fails_as_a_download_error_that_says_so(monkeypatch, socks_port, scheme):
    monkeypatch.setenv(f"{scheme}_proxy", f"socks5://someone:hidden@127.0.0.1:{socks_port}")
    with pytest.raises(download.DownloadError, match="SOCKS") as caught:
        download.http_open(f"{scheme}://cdn.example/file", timeout=5)
    assert f"{scheme}_proxy" in str(caught.value)
    assert "hidden" not in str(caught.value) and "someone" not in str(caught.value)


def test_an_answer_that_is_not_http_is_a_download_error(socks_port):
    with pytest.raises(download.DownloadError, match="cannot reach"):
        download.http_open(f"http://127.0.0.1:{socks_port}/file", timeout=5)
