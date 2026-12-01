# SPDX-License-Identifier: GPL-3.0-or-later
"""Stop ends a download that is still connecting (#1918).

A publisher host that never answers (Strinova's CDN handed out a dead address, #1905) held a
download in ``connect()`` for the whole 60 s socket timeout, and the retry loop dialled again:
Stop only reached body reads. The connect itself now watches the token.

The "dead server" here is a local listening socket whose one-slot backlog is already full:
Linux then drops further SYNs, so a connect neither succeeds nor fails.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest

from nadare.core import download
from nadare.core.events import Cancel, Cancelled

#: The socket timeout under test is long; Stop must win well before it.
LONG = 60
#: What "at once" means on a loaded CI runner.
PROMPT = 5.0


@pytest.fixture
def dead_server():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(0)
    port = srv.getsockname()[1]
    filler = socket.create_connection(("127.0.0.1", port), timeout=2)  # fills the backlog
    probe = socket.socket()
    probe.settimeout(0.3)
    try:
        probe.connect(("127.0.0.1", port))
    except TimeoutError:
        pass
    else:
        pytest.skip("this host completes connects past a full backlog")
    finally:
        probe.close()
    try:
        yield port
    finally:
        filler.close()
        srv.close()


def _stop_after(token: Cancel, seconds: float) -> threading.Timer:
    timer = threading.Timer(seconds, token.cancel)
    timer.daemon = True
    timer.start()
    return timer


def _timed(call):
    started = time.monotonic()
    with pytest.raises(Cancelled):
        call()
    return time.monotonic() - started


def test_stop_ends_a_text_fetch_that_is_still_connecting(dead_server):
    token = Cancel()
    _stop_after(token, 0.3)
    took = _timed(
        lambda: download.http_get(
            f"http://127.0.0.1:{dead_server}/index.json", timeout=LONG, cancel=token
        )
    )
    assert took < PROMPT


def test_stop_ends_a_post_that_is_still_connecting(dead_server):
    token = Cancel()
    _stop_after(token, 0.3)
    took = _timed(
        lambda: download.http_post(
            f"http://127.0.0.1:{dead_server}/api", b"{}", timeout=LONG, cancel=token
        )
    )
    assert took < PROMPT


@pytest.mark.parametrize("pooled", [False, True], ids=["urllib", "pool"])
def test_stop_ends_a_file_download_that_is_still_connecting(dead_server, tmp_path, pooled):
    """The whole retry loop: Stop during the connect ends it, with no second attempt."""
    token = Cancel()
    _stop_after(token, 0.3)
    pool = download.HttpClientPool(timeout=LONG) if pooled else None
    try:
        took = _timed(
            lambda: download.download(
                f"http://127.0.0.1:{dead_server}/pack.bin",
                tmp_path / "pack.bin",
                timeout=LONG,
                retries=3,
                cancel=token,
                pool=pool,
            )
        )
    finally:
        if pool is not None:
            pool.close()
    assert took < PROMPT
    assert not (tmp_path / "pack.bin").exists()


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_stop_ends_a_pooled_open_that_is_still_connecting(dead_server, scheme):
    token = Cancel()
    _stop_after(token, 0.3)
    with download.HttpClientPool(timeout=LONG) as pool:
        took = _timed(lambda: pool.open(f"{scheme}://127.0.0.1:{dead_server}/", cancel=token))
    assert took < PROMPT


def test_without_stop_the_connect_still_ends_at_its_timeout(dead_server):
    """No token, or a token never set: the socket timeout still bounds the connect."""
    started = time.monotonic()
    with pytest.raises(download.DownloadError):
        download.http_get(f"http://127.0.0.1:{dead_server}/", timeout=1, cancel=Cancel())
    assert time.monotonic() - started < PROMPT


def test_a_watched_connect_to_a_live_server_still_works():
    """The watched connect hands back a normal blocking socket with the caller's timeout."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def answer():
        conn, _ = srv.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    worker = threading.Thread(target=answer, daemon=True)
    worker.start()
    try:
        body = download.http_get(f"http://127.0.0.1:{port}/", timeout=5, cancel=Cancel())
    finally:
        worker.join(timeout=5)
        srv.close()
    assert body == b"ok"


def test_the_watched_connect_keeps_the_timeout_and_blocking_mode():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        sock = download._cancellable_connect(Cancel())(
            ("127.0.0.1", srv.getsockname()[1]), 7, None
        )
        try:
            assert sock.gettimeout() == 7
        finally:
            sock.close()
    finally:
        srv.close()
