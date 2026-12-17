# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Only Nadare hosts get the build in the default User-Agent (#2417, #2491)."""

from __future__ import annotations

import io
import re
import urllib.request

import pytest
from test_download import _FakeConn

from nadare import __version__
from nadare.core import download, kurotokens, tls


def test_user_agent_names_the_build():
    assert download.USER_AGENT.startswith(f"nadare-launcher/{__version__} ")


def test_user_agent_keeps_the_prefix_and_project_link():
    # Log filters and the Cloudflare counts match on the "nadare-launcher/" prefix.
    assert re.fullmatch(
        r"nadare-launcher/\S+ \(\+https://github\.com/frostlinuxdev/nadare\)", download.USER_AGENT
    )


@pytest.mark.parametrize(
    "host",
    ["nadare.app", "index.nadare.app", "flatpak.nadare.app", "cdn.INDEX.Nadare.APP:443"],
)
def test_project_hosts_get_the_build(host):
    own = download._request(f"https://{host}/holds.json")
    assert own.get_header("User-agent") == download.USER_AGENT


@pytest.mark.parametrize(
    "host",
    [
        "nadare.app.evil.com",
        "evilnadare.app",
        "nadare.app@other.example",
        "raw.githubusercontent.com",
        "publisher.example",
    ],
)
def test_other_hosts_get_a_generic_agent(host):
    request = download._request(f"https://{host}/nadare.app?mirror=index.nadare.app")
    assert request.get_header("User-agent") == "HTTPClient"


def test_a_caller_header_still_wins():
    agent = "STOVEAPIClient/3.0"
    request = download._request("https://x.example/", headers={"User-Agent": agent})
    assert request.get_header("User-agent") == agent
    redirected = download._SafeRedirectHandler().redirect_request(
        request, None, 302, "Found", {}, "https://cdn.example/file"
    )
    assert redirected.get_header("User-agent") == agent


def test_urllib_selects_the_agent_at_each_hop():
    handler = download._SafeRedirectHandler()
    req = download._request("https://index.nadare.app/a")
    for url, expected in [
        ("https://cdn.example/b", "HTTPClient"),
        ("https://flatpak.nadare.app/c", download.USER_AGENT),
    ]:
        req = handler.redirect_request(req, None, 302, "Found", {}, url)
        assert req.get_header("User-agent") == expected


def test_pool_selects_the_agent_at_each_hop(monkeypatch):
    pool = download.HttpClientPool()
    conn = _FakeConn(
        [
            (302, {"Location": "https://cdn.example/b"}, b""),
            (302, {"Location": "https://index.nadare.app/c"}, b""),
            (200, {}, b""),
        ]
    )
    monkeypatch.setattr(pool, "_connection", lambda *args: conn)
    pool.open("https://nadare.app/a").close()
    assert [headers["User-Agent"] for _, headers in conn.sent] == [
        download.USER_AGENT,
        "HTTPClient",
        download.USER_AGENT,
    ]


def test_kuro_catalog_uses_the_index_host(monkeypatch):
    agents = []

    def capture(self, request, **kwargs):
        agents.append(request.get_header("User-agent"))
        return io.BytesIO(b"{}")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", capture)
    for host in ("raw.githubusercontent.com", "index.nadare.app"):
        kurotokens._fetch(f"https://{host}/catalog/kuro-tokens.json")
    assert agents == ["HTTPClient", download.USER_AGENT]


def test_tls_diagnostic_omits_the_interpreter_version(monkeypatch):
    agents = []

    def capture(self, request):
        agents.append(request.get_header("User-agent"))
        raise OSError("offline")

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", capture)
    monkeypatch.setattr(urllib.request, "_opener", None)
    tls.check_forged_chain_hosts()
    assert agents == ["HTTPClient", "HTTPClient"]
