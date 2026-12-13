# SPDX-License-Identifier: GPL-3.0-or-later
"""New connections try a host's addresses side by side (#2007).

A name that announces IPv6 while the network drops it made every new connection (each
range worker, pooled host, retry) wait the whole socket timeout on the first address before
trying IPv4: downloads sat at 0 %, and store/news calls timed out. The addresses of both
families are now interleaved (RFC 8305) and the next one is dialled 250 ms after the
previous while that one is still pending; the first that connects wins and the rest are
closed. The caller's timeout still bounds the whole connect.

The "blackhole" is a local listening socket whose one-slot backlog is already full: a
connect to it neither succeeds nor fails, the same stand-in as the #1918/#1919 tests.
"""

from __future__ import annotations

import contextlib
import errno
import os
import socket
import time

import pytest
from _timing import scaled

from nadare.core import download
from nadare.core.events import Cancel

#: The name whose answers the tests script; nothing is ever looked up for it.
HOST = "dual-stack.example"
#: The socket timeout the fetch is given: long enough that a stall is unmistakable.
SLOW = 5
#: What "answered promptly" means: scaled for a loaded runner, but kept well under SLOW, so a
#: fetch that waits out the whole timeout still fails.
PROMPT = min(scaled(1.0), SLOW / 2)


def _info(family: int, sockaddr: tuple) -> tuple:
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


@pytest.fixture
def dead_port():
    """A port that accepts no further connects (a full backlog drops their SYNs)."""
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
def dual_stack(monkeypatch, dead_port):
    """``HOST`` answers with the blackhole address first, then a working server."""
    from _httpserver import Server

    server = Server({"/ok": b"ok"})
    working_port = int(server.url.rsplit(":", 1)[1])
    real = socket.getaddrinfo

    def lookup(host, port, *args, **kwargs):
        if host != HOST:
            return real(host, port, *args, **kwargs)
        return [
            _info(socket.AF_INET, ("127.0.0.1", dead_port)),
            _info(socket.AF_INET, ("127.0.0.1", working_port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    try:
        yield working_port
    finally:
        server.close()


def _timed(call):
    started = time.monotonic()
    result = call()
    return result, time.monotonic() - started


@pytest.mark.parametrize("watched", [False, True], ids=["no-stop-token", "stop-token"])
def test_a_dropped_first_address_does_not_stall_a_fetch(dual_stack, watched):
    kwargs = {"cancel": Cancel()} if watched else {}
    body, took = _timed(lambda: download.http_get(f"http://{HOST}/ok", timeout=SLOW, **kwargs))
    assert body == b"ok"
    assert took < PROMPT


def test_a_dropped_first_address_does_not_stall_a_pooled_download(dual_stack, tmp_path):
    dest = tmp_path / "pack.bin"
    with download.HttpClientPool(timeout=SLOW) as pool:
        _, took = _timed(
            lambda: download.download(
                f"http://{HOST}/ok", dest, timeout=SLOW, retries=1, pool=pool
            )
        )
    assert dest.read_bytes() == b"ok"
    assert took < PROMPT


def test_a_refused_address_falls_through_to_the_working_one(dual_stack, dead_port, monkeypatch):
    """A hard refusal of the first address still reaches the second one at once."""
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    refused_port = dead.getsockname()[1]
    dead.close()  # nothing listens there: the connect is refused immediately
    real = socket.getaddrinfo
    working_port = dual_stack

    def lookup(host, port, *args, **kwargs):
        if host != HOST:
            return real(host, port, *args, **kwargs)
        return [
            _info(socket.AF_INET, ("127.0.0.1", refused_port)),
            _info(socket.AF_INET, ("127.0.0.1", working_port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    body, took = _timed(lambda: download.http_get(f"http://{HOST}/ok", timeout=SLOW))
    assert body == b"ok"
    assert took < PROMPT


def test_the_connect_keeps_the_caller_timeout_overall(dead_port, monkeypatch):
    """Two addresses that never answer must not each be given the whole timeout."""
    real = socket.getaddrinfo

    def lookup(host, port, *args, **kwargs):
        if host != HOST:
            return real(host, port, *args, **kwargs)
        # Enough addresses that giving each one the whole timeout would show.
        return [_info(socket.AF_INET, ("127.0.0.1", dead_port))] * 8

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        download._dial((HOST, 80), 1, None)
    took = time.monotonic() - started
    # The 1 s budget is shared by all 8 addresses; one second each would take 8 s.
    assert 0.5 < took < min(scaled(1.9), 4.0)


def test_address_families_are_interleaved():
    six = _info(socket.AF_INET6, ("::1", 443, 0, 0))
    six2 = _info(socket.AF_INET6, ("::2", 443, 0, 0))
    four = _info(socket.AF_INET, ("127.0.0.1", 443))
    four2 = _info(socket.AF_INET, ("127.0.0.2", 443))
    assert [info[0] for info in download._interleaved_addresses([six, six2, four, four2])] == [
        socket.AF_INET6,
        socket.AF_INET,
        socket.AF_INET6,
        socket.AF_INET,
    ]
    # The family the resolver answered first goes first, and the rest alternate.
    assert [info[0] for info in download._interleaved_addresses([four, four2, six])] == [
        socket.AF_INET,
        socket.AF_INET6,
        socket.AF_INET,
    ]


#: A connect attempt that is still pending when the loop looks at it.
PENDING = errno.EINPROGRESS


class _FakeSocket:
    """What the connect code sees instead of a socket; a real fd so ``select`` can watch it."""

    def __init__(self, fd: int, code: int) -> None:
        self._fd = fd
        self._code = code
        self.closed = False
        self.timeout: object = "unset"
        self.dialled_at: float | None = None

    def fileno(self) -> int:
        return self._fd

    def bind(self, address: object) -> None:
        pass

    def setblocking(self, flag: bool) -> None:
        pass

    def settimeout(self, value: object) -> None:
        self.timeout = value

    def connect_ex(self, target: object) -> int:
        self.dialled_at = time.monotonic()
        return self._code

    def getsockopt(self, level: int, option: int) -> int:
        return 0

    def close(self) -> None:
        self.closed = True


@contextlib.contextmanager
def _fake_host(monkeypatch, codes):
    """``HOST`` answers with two addresses whose dialling ``codes`` script, in order.

    An entry is a ``connect_ex`` result, or an exception raised while the address is set up
    (its socket is never created). The first address gets a pipe's read end as its fd, which
    ``select`` never calls writable, so an attempt on it stays pending for good; the second
    gets a socketpair end, writable at once.
    """
    quiet = os.pipe()
    ready = socket.socketpair()
    made: list[_FakeSocket] = []
    fds = [quiet[0], ready[0].fileno()]
    attempts = 0

    def factory(family: int, kind: int, proto: int) -> _FakeSocket:
        nonlocal attempts
        index = attempts
        attempts += 1
        code = codes[index]
        if isinstance(code, BaseException):
            raise code
        sock = _FakeSocket(fds[index], code)
        made.append(sock)
        return sock

    monkeypatch.setattr(socket, "socket", factory)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [
            _info(socket.AF_INET6, ("::1", 443, 0, 0)),
            _info(socket.AF_INET, ("127.0.0.1", 443)),
        ],
    )
    try:
        yield made
    finally:
        for fd in quiet:
            os.close(fd)
        for sock in ready:
            sock.close()


def test_the_first_address_that_connects_wins_and_the_others_are_closed(monkeypatch):
    with _fake_host(monkeypatch, [PENDING, PENDING]) as made:
        winner = download._dial((HOST, 443), 3, None)
        first, second = made
        assert winner is second
        assert not second.closed
        assert first.closed  # a connection that lost is not left open
        assert second.timeout == 3  # the caller's timeout is on the socket it gets


def test_an_address_the_kernel_answers_at_once_falls_through_to_the_next(monkeypatch):
    with _fake_host(monkeypatch, [errno.EAFNOSUPPORT, PENDING]) as made:
        winner = download._dial((HOST, 443), 3, None)
        assert winner is made[1]
        assert made[0].closed


def test_an_address_that_cannot_be_set_up_falls_through_to_the_next(monkeypatch):
    """IPv6 switched off on the machine: its socket cannot even be made, IPv4 still works."""
    gone = OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
    with _fake_host(monkeypatch, [gone, PENDING]) as made:
        winner = download._dial((HOST, 443), 3, None)
        assert winner is made[0]


def test_the_next_address_is_dialled_after_a_short_delay(monkeypatch):
    with _fake_host(monkeypatch, [PENDING, PENDING]) as made:
        download._dial((HOST, 443), 3, None)
    gap = made[1].dialled_at - made[0].dialled_at
    # RFC 8305 asks for a quarter second of head start; a literal bound, so a delay set to
    # zero (all addresses at once) fails here.
    assert 0.2 <= gap < 2.0


def test_a_socket_numbered_past_1023_still_connects():
    """Nadare raises its own file limit (core/fdlimit.py), so a busy session can hand a dial a
    descriptor past select()'s 1024 ceiling; waiting on it must still work."""
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 1200
    if hard != resource.RLIM_INFINITY and hard < want:
        pytest.skip("hard file limit below 1200")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, want), hard))
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    fillers: list[int] = []
    try:
        while True:
            fd = os.open(os.devnull, os.O_RDONLY)
            fillers.append(fd)
            if fd >= 1030:
                break
        real_socket = socket.socket
        seen: list[int] = []

        class Recording(real_socket):  # type: ignore[misc, valid-type]
            def connect_ex(self, target):  # noqa: ANN001
                seen.append(self.fileno())
                code = super().connect_ex(target)
                # Report "in flight" so the wait path runs even on loopback.
                return errno.EINPROGRESS if code == 0 else code

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(download.socket, "socket", Recording)
            sock = download._happy_connect(("127.0.0.1", server.getsockname()[1]), 5, None, None)
        sock.close()
        assert seen and seen[0] > 1023
    finally:
        for fd in fillers:
            os.close(fd)
        server.close()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
