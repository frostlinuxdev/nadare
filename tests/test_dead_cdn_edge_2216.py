# SPDX-License-Identifier: GPL-3.0-or-later
"""A CDN address that never answers is left behind quickly (#2216).

HoYo's download hosts answer DNS with one CDN out of several, with TTLs of 15-60 s. When the
CDN picked for a network is one that network cannot reach (TCP SYNs never answered), every
connect used to wait the caller's whole timeout (60 s), and every retry dialled the same dead
address again, so a download sat at 0 B/s for minutes and then ended with "timed out".

Now:
- the connect phase is capped at :data:`download.CONNECT_TIMEOUT`, while the socket handed
  back keeps the caller's (read) timeout;
- an address that never answered is remembered for :data:`download.DEAD_ADDRESS_TTL`
  seconds and dialled after every other address;
- when every address a lookup returns is one of those, the name is looked up again (the
  publisher's DNS may hand out another CDN), up to :data:`download.RELOOKUPS` times;
- the error names the address that did not answer.

The "dead" server is the full-backlog socket used by the #1918/#1919/#2007 tests.
"""

from __future__ import annotations

import socket
import time

import pytest

from nadare.core import download, friendly

HOST = "cdn.example"
#: The caller's timeout: long enough that waiting it out is unmistakable.
SLOW = 5
PROMPT = 1.5


def _info(port: int) -> tuple:
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))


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
def working_port():
    from _httpserver import Server

    server = Server({"/ok": b"ok"})
    try:
        yield int(server.url.rsplit(":", 1)[1])
    finally:
        server.close()


@pytest.fixture
def short_connect(monkeypatch):
    monkeypatch.setattr(download, "CONNECT_TIMEOUT", 0.5)


def _script(monkeypatch, answers):
    """``HOST`` resolves to ``answers[n]`` on the n-th lookup (the last answer repeats)."""
    real = socket.getaddrinfo
    seen: list[int] = []

    def lookup(host, port, *args, **kwargs):
        if host != HOST:
            return real(host, port, *args, **kwargs)
        seen.append(1)
        return [_info(p) for p in answers[min(len(seen), len(answers)) - 1]]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return seen


def _timed(call):
    started = time.monotonic()
    result = call()
    return result, time.monotonic() - started


def test_the_connect_phase_is_capped_below_the_caller_timeout(
    monkeypatch, short_connect, dead_port
):
    _script(monkeypatch, [[dead_port]])
    started = time.monotonic()
    with pytest.raises(download.ServerNotResponding):
        download._dial((HOST, 443), SLOW, None)
    assert time.monotonic() - started < PROMPT


def test_a_connected_socket_keeps_the_caller_timeout(monkeypatch, short_connect, working_port):
    _script(monkeypatch, [[working_port]])
    sock = download._dial((HOST, 443), SLOW, None)
    try:
        assert sock.gettimeout() == SLOW
    finally:
        sock.close()


def test_a_dead_address_sends_the_next_connect_to_a_fresh_lookup(
    monkeypatch, short_connect, dead_port, working_port
):
    """The resolver first hands out the dead CDN; asked again, it names another one."""
    seen = _script(monkeypatch, [[dead_port], [dead_port], [working_port]])
    with pytest.raises(download.ServerNotResponding):
        download._dial((HOST, 443), SLOW, None)
    sock, took = _timed(lambda: download._dial((HOST, 443), SLOW, None))
    try:
        assert sock.getpeername()[1] == working_port
    finally:
        sock.close()
    assert took < PROMPT
    assert len(seen) == 3


@pytest.mark.parametrize("pooled", [False, True], ids=["urllib", "pool"])
def test_a_download_retry_reaches_the_other_cdn(
    monkeypatch, short_connect, dead_port, working_port, tmp_path, pooled
):
    """End to end: the first try meets the dead CDN, the retry gets the working one."""
    _script(monkeypatch, [[dead_port], [dead_port], [working_port]])
    dest = tmp_path / "pack.bin"
    pool = download.HttpClientPool(timeout=SLOW) if pooled else None
    try:
        _, took = _timed(
            lambda: download.download(
                f"http://{HOST}/ok", dest, timeout=SLOW, retries=2, backoff=0, pool=pool
            )
        )
    finally:
        if pool is not None:
            pool.close()
    assert dest.read_bytes() == b"ok"
    assert took < SLOW


def test_a_dead_address_is_dialled_after_the_others(
    monkeypatch, short_connect, dead_port, working_port
):
    _script(monkeypatch, [[dead_port]])
    with pytest.raises(download.ServerNotResponding):
        download._dial((HOST, 443), SLOW, None)
    # Now the resolver lists the dead one first: the working one must not wait behind it.
    _script(monkeypatch, [[dead_port, working_port]])
    monkeypatch.setattr(download, "HAPPY_EYEBALLS_DELAY", 2.0)
    sock, took = _timed(lambda: download._dial((HOST, 443), SLOW, None))
    try:
        assert sock.getpeername()[1] == working_port
    finally:
        sock.close()
    assert took < PROMPT


def test_lookups_stop_after_the_relookup_limit(monkeypatch, short_connect, dead_port):
    seen = _script(monkeypatch, [[dead_port]])
    with pytest.raises(download.ServerNotResponding):
        download._dial((HOST, 443), SLOW, None)
    seen.clear()
    with pytest.raises(download.ServerNotResponding):
        download._dial((HOST, 443), SLOW, None)
    assert len(seen) == 1 + download.RELOOKUPS


def test_a_dead_address_is_forgotten_after_its_ttl(monkeypatch, short_connect, dead_port):
    seen = _script(monkeypatch, [[dead_port]])
    monkeypatch.setattr(download, "DEAD_ADDRESS_TTL", 0.0)
    with pytest.raises(download.ServerNotResponding):
        download._dial((HOST, 443), SLOW, None)
    seen.clear()
    with pytest.raises(download.ServerNotResponding):
        download._dial((HOST, 443), SLOW, None)
    assert len(seen) == 1


def test_a_refused_address_is_not_remembered_as_dead(monkeypatch, short_connect):
    gone = socket.socket()
    gone.bind(("127.0.0.1", 0))
    port = gone.getsockname()[1]
    gone.close()
    _script(monkeypatch, [[port]])
    with pytest.raises(OSError):
        download._dial((HOST, 443), SLOW, None)
    assert not download._dead_addresses()


def test_the_error_names_the_address_that_did_not_answer(monkeypatch, short_connect, dead_port):
    _script(monkeypatch, [[dead_port]])
    with pytest.raises(download.ServerNotResponding) as caught:
        download._dial((HOST, 443), SLOW, None)
    assert caught.value.host == HOST
    assert caught.value.addresses == ("127.0.0.1",)
    assert "127.0.0.1" in str(caught.value)
    plain = friendly.explain(caught.value)
    assert HOST in plain and "127.0.0.1" in plain
    assert "DNS" in plain
