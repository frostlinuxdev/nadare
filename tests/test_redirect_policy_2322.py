# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 architecture 6: one redirect policy for both HTTP stacks in core/download.

The urllib opener (``_SafeRedirectHandler``) and the pooled client (``HttpClientPool``)
each checked redirects by hand and had drifted: the pool compared a downgrade only
with the first URL, so http -> https -> http went through, and an unparsable target
raised a plain DownloadError that retry loops then retried. Both now call
``download.check_redirect``.
"""

from __future__ import annotations

import pytest
from test_download import _FakeConn

from nadare.core import download as dl

ORIGIN = ("https", "good.example", 443)


def test_a_same_origin_redirect_keeps_credentials():
    target, keep = dl.check_redirect(
        "https://good.example/a", "/b", origin=ORIGIN, redirect_allowed=None
    )
    assert target == "https://good.example/b"
    assert keep is True


def test_another_origin_drops_credentials():
    target, keep = dl.check_redirect(
        "https://good.example/a", "https://cdn.example/b", origin=ORIGIN, redirect_allowed=None
    )
    assert target == "https://cdn.example/b"
    assert keep is False


@pytest.mark.parametrize(
    ("current", "origin"),
    [
        ("https://good.example/a", ORIGIN),  # the previous hop was https
        ("https://good.example/a", ("http", "good.example", 80)),  # http -> https -> http
        ("http://good.example/a", ORIGIN),  # the first URL was https
    ],
)
def test_no_hop_may_fall_back_to_http_after_https(current, origin):
    with pytest.raises(dl.RedirectRefused, match="insecure"):
        dl.check_redirect(current, "http://good.example/b", origin=origin, redirect_allowed=None)


def test_plain_http_may_stay_plain_http():
    target, _ = dl.check_redirect(
        "http://good.example/a",
        "http://good.example/b",
        origin=("http", "good.example", 80),
        redirect_allowed=None,
    )
    assert target == "http://good.example/b"


def test_an_unparsable_target_is_refused_not_retried():
    with pytest.raises(dl.RedirectRefused, match="invalid port"):
        dl.check_redirect(
            "https://good.example/a",
            "https://good.example:abc/b",
            origin=ORIGIN,
            redirect_allowed=None,
        )


def test_the_allow_list_sees_the_resolved_target():
    seen: list[str] = []
    with pytest.raises(dl.RedirectRefused, match="disallowed"):
        dl.check_redirect(
            "https://good.example/a",
            "/b",
            origin=ORIGIN,
            redirect_allowed=lambda url: seen.append(url) or False,
        )
    assert seen == ["https://good.example/b"]


def test_the_pool_refuses_http_https_http(monkeypatch):
    pool = dl.HttpClientPool()
    conn = _FakeConn(
        [
            (302, {"Location": "https://good.example/b"}, b""),
            (302, {"Location": "http://good.example/c"}, b""),
        ]
    )
    monkeypatch.setattr(pool, "_connection", lambda *a: conn)
    with pytest.raises(dl.RedirectRefused, match="insecure"):
        pool.open("http://good.example/a")


def test_the_pool_refuses_an_unparsable_target_without_a_retry(monkeypatch):
    pool = dl.HttpClientPool()
    conn = _FakeConn([(302, {"Location": "https://good.example:abc/b"}, b"")])
    monkeypatch.setattr(pool, "_connection", lambda *a: conn)
    with pytest.raises(dl.RedirectRefused):
        pool.open("https://good.example/a")


@pytest.mark.parametrize("stack", ["pool", "urllib"])
def test_both_stacks_ask_the_shared_check(monkeypatch, stack):
    asked: list[str] = []
    real = dl.check_redirect

    def spy(current, location, **kwargs):
        asked.append(location)
        return real(current, location, **kwargs)

    monkeypatch.setattr(dl, "check_redirect", spy)
    if stack == "pool":
        pool = dl.HttpClientPool()
        conn = _FakeConn([(302, {"Location": "/b"}, b""), (200, {"Content-Length": "2"}, b"ok")])
        monkeypatch.setattr(pool, "_connection", lambda *a: conn)
        pool.open("https://good.example/a").close()
    else:
        import urllib.request

        handler = dl._SafeRedirectHandler()
        req = urllib.request.Request("https://good.example/a")
        # urllib joins Location with the request URL before asking.
        handler.redirect_request(req, None, 302, "Found", {}, "https://good.example/b")
    assert asked in (["/b"], ["https://good.example/b"])
