# SPDX-License-Identifier: GPL-3.0-or-later
import json

import pytest
from test_pgr_bundle_index import _bundle_index, _fetch, _routes

from nadare.core import directdl, indexfetch, releasesig
from nadare.core.sources import pgr, wuwa

BASE = "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/"
URL = BASE + "new_{key}/index.json"
ROW = {"reader": "kuro-bundle", "url": URL, "key": "abcdefgh"}
NEW = URL.replace("{key}", "abcdefgh")


@pytest.fixture
def feed(monkeypatch):
    monkeypatch.setenv("NADARE_INDEX_BASE", "https://index.example/")
    state = {"pgr": ROW.copy()}

    def verify(path, signature):
        if signature != "fixture":
            raise releasesig.SignatureError("bad")
        assert json.loads(path.read_bytes())["version"] == 1

    def read(url, **kwargs):
        if state.get("offline"):
            raise TimeoutError
        envelope = {"body": json.dumps({"version": 1, "sources": state})}
        if state.get("signature", True):
            envelope["signature"] = state.get("signature", "fixture")
        return json.dumps(envelope).encode()

    monkeypatch.setattr(releasesig, "verify_detached", verify)
    monkeypatch.setattr(indexfetch, "open_bytes", read)
    return state


def updated():
    routes = _routes(bundle=None)
    routes[NEW] = json.dumps(_bundle_index()).encode()
    return _fetch(routes)


@pytest.mark.parametrize(
    "bad",
    [
        {"url": URL.replace(".com/", ".com.evil/")},
        {"reader": "exec"},
        {"url": URL.replace("https:", "http:")},
        {"key": "../escape"},
        {"downgrade": True},
        {"signature": "invalid"},
        {"signature": None},
        {},
    ],
)
def test_fresh_signed_only(feed, bad):
    assert pgr.resolve(updated()).version == "7.0.0"
    if "signature" in bad:
        feed.update(bad)
    elif bad:
        feed["pgr"].update(bad)
    else:
        feed.clear()
    seen = []

    def fetch(url, headers=None):
        seen.append(url)
        return updated()(url, headers)

    assert pgr.resolve(fetch).version == "4.9.0"
    assert seen[0] == pgr.BUNDLE_INDEX_URL


def test_offline_rechecks_signature(feed, monkeypatch):
    assert pgr.resolve(updated()).version == "7.0.0"
    feed["offline"] = True
    assert pgr.resolve(updated()).version == "7.0.0"

    def reject(*args):
        raise releasesig.SignatureError("bad")

    monkeypatch.setattr(releasesig, "verify_detached", reject)
    assert pgr.resolve(updated()).version == "4.9.0"


def test_token_reader_keeps_newer_bundle_guard(feed):
    feed["pgr"]["reader"] = "kuro-token"
    routes = _routes(bundle=_bundle_index())
    routes[NEW] = routes.pop(pgr.index_url())
    with pytest.raises(directdl.DirectError, match="7.0.0"):
        pgr.resolve(_fetch(routes))


def test_wuwa_bundle_tier(feed, monkeypatch):
    feed["wuwa"] = ROW
    monkeypatch.setattr(wuwa.kuro, "resolve_bundle", lambda url, **kw: (url, kw["tier"]))
    assert wuwa.resolve(quality="uhd") == (NEW, "uhd")


def test_removed_document_does_not_revive_cache(feed, monkeypatch):
    from nadare.core import download

    assert pgr.resolve(updated()).version == "7.0.0"

    def missing(*args, **kwargs):
        raise download.HTTPStatusError("gone", status=404)

    monkeypatch.setattr(indexfetch, "open_bytes", missing)
    assert pgr.resolve(updated()).version == "4.9.0"
