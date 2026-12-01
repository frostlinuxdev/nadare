# SPDX-License-Identifier: GPL-3.0-or-later
"""#1798: a streamed (ranged) archive applies the plan's redirect allow-list to every read."""

from __future__ import annotations

import pytest
from _httpserver import Server

from nadare.core import directdl
from nadare.core.download import DownloadError
from nadare.core.rangefile import RangeError, RangePart, RangeReader

DATA = bytes((i * 13) & 0xFF for i in range(100_000))


@pytest.fixture
def server():
    s = Server({"/real": DATA, "/other": DATA})
    yield s
    s.close()


def _only_real(url: str) -> bool:
    return url.endswith("/real")


def _reader(s: Server, **kw) -> RangeReader:
    return RangeReader(
        [RangePart(s.url + "/start", len(DATA))],
        block_size=4096,
        backoff=0,
        redirect_allowed=_only_real,
        **kw,
    )


def test_a_redirect_to_an_allowed_host_is_followed(server):
    server.redirects["/start"] = server.url + "/real"
    with _reader(server) as r:
        assert r.read(10) == DATA[:10]
        r.seek(90_000)
        assert r.read(10) == DATA[90_000:90_010]


def test_a_redirect_elsewhere_is_refused_on_the_first_read(server):
    server.redirects["/start"] = server.url + "/other"
    with _reader(server) as r, pytest.raises((DownloadError, OSError)):
        r.read(10)
    assert "/other" not in server.requests


def test_a_redirect_elsewhere_is_refused_on_a_later_range_read(server):
    server.redirects["/start"] = server.url + "/real"
    with _reader(server) as r:
        assert r.read(10) == DATA[:10]
        server.redirects["/start"] = server.url + "/other"
        r.seek(90_000)
        with pytest.raises((DownloadError, OSError)):
            r.read(10)
    assert "/other" not in server.requests


def test_the_size_probe_applies_the_allow_list_too(server):
    server.redirects["/start"] = server.url + "/other"
    with pytest.raises((DownloadError, OSError, RangeError)):
        RangeReader([server.url + "/start"], redirect_allowed=_only_real, backoff=0).read(1)
    assert "HEAD /other" not in server.requests


def test_a_plan_may_stream_an_archive_with_a_redirect_allow_list():
    archive = directdl.Archive(
        name="a.zip",
        source=directdl.RemoteFile(path="a.zip", url="https://example.invalid/a.zip", size=10),
        unwrap=("zip",),
        stream=True,
    )
    plan = directdl.Plan(
        game_tag="t", version="1", archives=(archive,), redirect_allowed=lambda url: True
    )
    directdl._validate_plan(plan)  # no longer refused

