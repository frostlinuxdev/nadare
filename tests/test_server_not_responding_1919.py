# SPDX-License-Identifier: GPL-3.0-or-later
"""A publisher host that never answers is named in plain words (#1919).

Strinova's CDN name sometimes resolves (GeoDNS) to an address that never answers (#1905).
Nadare used to stall for the socket timeout and then say "could not reach the download
server, check that this computer is online", which is wrong: the PC is online, the
publisher's server is not answering. A connect timeout now carries the host, and the
failure dialog says that server is not responding, and what to try.

The "dead server" is a local listening socket whose one-slot backlog is already full
(further connects neither succeed nor fail), as in the #1918 tests.
"""

from __future__ import annotations

import os
import socket
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from nadare.core import download, friendly  # noqa: E402
from nadare.core.backends import BackendError  # noqa: E402
from nadare.core.events import Cancel  # noqa: E402

HOST = "resource-download.strinova.com"


@pytest.fixture
def dead_port():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(0)
    port = srv.getsockname()[1]
    filler = socket.create_connection(("127.0.0.1", port), timeout=2)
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


@pytest.fixture
def publisher_name(monkeypatch):
    """The publisher's name resolves to the local test address only (no real lookup)."""
    real = socket.getaddrinfo

    def lookup(host, port, *args, **kwargs):
        if host == HOST:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return HOST


def _plain(exc: BaseException) -> str:
    return friendly.split(friendly.user_text(exc))[0]


def _says_not_responding(exc: BaseException, host: str) -> str:
    plain = _plain(exc)
    assert plain.startswith(f"The download server {host} is not responding"), plain
    assert "Try again later" in plain
    return plain


@pytest.mark.parametrize("watched", [False, True], ids=["no-stop-token", "stop-token"])
def test_a_connect_timeout_names_the_host(dead_port, publisher_name, watched):
    kwargs = {"cancel": Cancel()} if watched else {}
    with pytest.raises(download.DownloadError) as caught:
        download.http_get(f"https://{publisher_name}:{dead_port}/index.json", timeout=1, **kwargs)
    plain = _says_not_responding(caught.value, publisher_name)
    assert "DNS" in plain  # a name can resolve elsewhere through another resolver
    assert "online" not in plain  # the PC is online; that advice was wrong here


@pytest.mark.parametrize("pooled", [False, True], ids=["urllib", "pool"])
def test_a_file_download_that_never_connects_names_the_host(
    dead_port, publisher_name, tmp_path, pooled
):
    pool = download.HttpClientPool(timeout=1) if pooled else None
    try:
        with pytest.raises(download.DownloadError) as caught:
            download.download(
                f"http://{publisher_name}:{dead_port}/pack.bin",
                tmp_path / "pack.bin",
                timeout=1,
                retries=2,
                backoff=0,
                cancel=Cancel(),
                pool=pool,
            )
    finally:
        if pool is not None:
            pool.close()
    _says_not_responding(caught.value, publisher_name)


def test_the_message_survives_the_backend_wrapping_it(dead_port, publisher_name):
    try:
        download.http_get(f"http://{publisher_name}:{dead_port}/", timeout=1)
    except download.DownloadError as exc:
        try:
            raise BackendError(f"Strinova: {exc}") from exc
        except BackendError as wrapped:
            text = friendly.user_text(wrapped)
    else:
        pytest.fail("the dead server answered")
    plain, details = friendly.split(text)
    assert plain.startswith(f"The download server {HOST} is not responding")
    assert details.startswith("Strinova: ")  # the raw text is still there


def test_an_address_without_a_name_gets_no_dns_advice(dead_port):
    with pytest.raises(download.DownloadError) as caught:
        download.http_get(f"http://127.0.0.1:{dead_port}/", timeout=1)
    plain = _says_not_responding(caught.value, "127.0.0.1")
    assert "DNS" not in plain


def test_a_refused_connection_is_still_the_general_network_message():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens: the connect is refused at once
    with pytest.raises(download.DownloadError) as caught:
        download.http_get(f"http://127.0.0.1:{port}/", timeout=1)
    assert _plain(caught.value).startswith("Nadare could not reach the download server")


def test_a_server_that_accepts_but_never_replies_is_not_called_unresponsive_on_connect():
    """Only a connect that never completes is this message; a slow reply stays general."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    held: list[socket.socket] = []

    def accept():
        conn, _ = srv.accept()
        held.append(conn)  # never answers

    worker = threading.Thread(target=accept, daemon=True)
    worker.start()
    try:
        with pytest.raises(download.DownloadError) as caught:
            download.http_get(f"http://127.0.0.1:{srv.getsockname()[1]}/", timeout=1)
    finally:
        worker.join(timeout=5)
        for conn in held:
            conn.close()
        srv.close()
    assert "is not responding" not in _plain(caught.value)


def test_the_error_carries_the_host_for_callers():
    exc = download.ServerNotResponding(HOST)
    assert isinstance(exc, TimeoutError)  # still retried like any timeout
    assert exc.host == HOST and HOST in str(exc)
