# SPDX-License-Identifier: GPL-3.0-or-later
"""#2119: Snowbreak's branch and CDN list come from the publisher, not a constant."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nadare.core import directdl as dd
from nadare.core import lastdiff
from nadare.core.sources import snowbreak

FIX = Path(__file__).parent / "fixtures" / "catalog"
#: The public index the launcher's downloader reads: one folder per branch.
INDEX = snowbreak.CDN + "?list-type=2&delimiter=/&max-keys=1000"
#: Newest branch in the recorded index (3.6.0.186) and the one before it.
NEWEST = "c34e2650e07e397c7e55e46b3266572c"
OLDER = "60dec7f061df68ce2b6fa0e84a90073c"
#: The second CDN the recorded ``cdn.json`` lists for the newest branch.
AKM = f"https://snowbreak-dl-akm.amazingseasuncdn.com/{NEWEST}/PC/updates/"
MANIFEST = (FIX / "snowbreak_manifest.json").read_bytes()


def _base(branch: str) -> str:
    return f"{snowbreak.CDN}{branch}/PC/updates/"


def _cdn_json(branch: str) -> str:
    return _base(branch) + "cdn.json"


def _manifest(branch: str) -> str:
    return _base(branch) + "manifest.json"


def _head(version: str, body: bytes = MANIFEST):
    """A branch that answers the small range read with ``version`` and the full read with
    ``body`` (the tests tell the two apart by the ``Range`` header)."""

    def route(headers):
        if "Range" in headers:
            return json.dumps({"version": version}).encode()
        return body

    return route


class Fetch:
    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, headers=None):
        self.calls.append((url, dict(headers or {})))
        if url not in self.routes:
            raise dd.DirectError("HTTP 404")
        value = self.routes[url]
        if isinstance(value, Exception):
            raise value
        if callable(value):
            return value(headers or {})
        return value


def _index() -> bytes:
    return (FIX / "snowbreak_index.xml").read_bytes()


def _cdn_fixture() -> bytes:
    return (FIX / "snowbreak_cdn.json").read_bytes()


def _standard(versions: dict[str, str]) -> dict:
    """The index, each listed branch's head, its cdn.json and the recorded manifest."""
    routes: dict = {INDEX: _index()}
    for branch, version in versions.items():
        routes[_manifest(branch)] = _head(version)
        routes[_cdn_json(branch)] = _cdn_fixture()
    return routes


def test_the_branch_is_read_from_the_public_index():
    """The index is asked first; the branch it names wins over the constant."""
    fetch = Fetch(_standard({NEWEST: "3.6.0.186"}))
    plan = snowbreak.resolve(fetch)
    assert fetch.calls[0][0] == INDEX
    assert "Range" not in fetch.calls[0][1]
    assert plan.version == "3.6.0.186"
    assert all(f.url.startswith(_base(NEWEST)) for f in plan.files)
    assert plan.files[0].url == _base(NEWEST) + "assets/" + plan.files[0].md5


def test_a_newer_branch_wins_over_the_hard_coded_one(monkeypatch):
    """A release line move shows up as a newer version in the index (#2119)."""
    monkeypatch.setattr(snowbreak, "BRANCHES", (OLDER,))
    fetch = Fetch(_standard({NEWEST: "3.6.0.186", OLDER: "3.6.0.140"}))
    plan = snowbreak.resolve(fetch)
    assert len(plan.files) == len(json.loads(MANIFEST)["paks"])
    assert all(f.url.startswith(_base(NEWEST)) for f in plan.files)
    # the constant's manifest was never read in full, only probed for its version
    assert all(
        _base(OLDER) not in url
        for url, headers in fetch.calls
        if "manifest" in url and "Range" not in headers
    )


def test_the_cdn_list_is_read_and_tried_in_order():
    """``cdn.json`` names the mirrors; a dead one is skipped for the next (#2119)."""
    routes = _standard({NEWEST: "3.6.0.186"})

    def dead_on_full_read(headers):
        if "Range" in headers:  # the branch probe still answers
            return json.dumps({"version": "3.6.0.186"}).encode()
        raise dd.DirectError("HTTP 503")

    routes[_manifest(NEWEST)] = dead_on_full_read
    routes[AKM + "manifest.json"] = _head("3.6.0.186")
    fetch = Fetch(routes)
    plan = snowbreak.resolve(fetch)
    assert (_cdn_json(NEWEST), {}) in fetch.calls
    assert all(f.url.startswith(AKM) for f in plan.files)
    assert plan.files[0].url == AKM + "assets/" + plan.files[0].md5


def test_an_unreadable_branch_head_is_skipped(monkeypatch):
    """A folder whose head does not carry a version is not taken for the current branch."""
    monkeypatch.setattr(snowbreak, "BRANCHES", (NEWEST,))
    routes = _standard({OLDER: "3.6.0.140"})
    routes[_manifest(NEWEST)] = b"<html>not a manifest</html>"
    fetch = Fetch(routes)
    plan = snowbreak.resolve(fetch)
    assert plan.files  # all() of nothing would pass (#2322 tests 7)
    assert all(f.url.startswith(_base(OLDER)) for f in plan.files)


def test_the_hard_coded_branch_stays_the_fallback_when_the_index_fails(monkeypatch):
    monkeypatch.setattr(snowbreak, "BRANCHES", (OLDER,))
    fetch = Fetch({_manifest(OLDER): MANIFEST})
    plan = snowbreak.resolve(fetch)
    assert plan.version == "3.6.0.186"
    assert fetch.calls[-1][0] == _manifest(OLDER)


@pytest.mark.parametrize("reply", [b"<html><body>denied</body></html>", b"not xml at all <<<", b""])
def test_an_unusable_index_keeps_the_old_path(monkeypatch, reply):
    monkeypatch.setattr(snowbreak, "BRANCHES", (OLDER,))
    fetch = Fetch({INDEX: reply, _manifest(OLDER): MANIFEST})
    plan = snowbreak.resolve(fetch)
    assert plan.version == "3.6.0.186"
    assert fetch.calls[-1][0] == _manifest(OLDER)


def test_an_index_without_a_branch_keeps_the_old_path(monkeypatch):
    monkeypatch.setattr(snowbreak, "BRANCHES", (OLDER,))
    empty = b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"/>'
    fetch = Fetch({INDEX: empty, _manifest(OLDER): MANIFEST})
    snowbreak.resolve(fetch)
    assert fetch.calls[-1][0] == _manifest(OLDER)


def test_a_broken_manifest_on_the_discovered_branch_falls_back(monkeypatch):
    """The old branch is still tried when the new one answers something unreadable."""
    monkeypatch.setattr(snowbreak, "BRANCHES", (OLDER,))
    routes = _standard({NEWEST: "3.6.0.186", OLDER: "3.6.0.140"})
    routes[_manifest(NEWEST)] = _head("3.6.0.186", b"not json")
    fetch = Fetch(routes)
    plan = snowbreak.resolve(fetch)
    assert plan.files  # all() of nothing would pass (#2322 tests 7)
    assert all(f.url.startswith(_base(OLDER)) for f in plan.files)


def test_an_unusable_cdn_list_keeps_the_index_host():
    fetch = Fetch(
        {
            INDEX: _index(),
            _manifest(NEWEST): _head("3.6.0.186"),
            _cdn_json(NEWEST): b"<html>gone</html>",
        }
    )
    plan = snowbreak.resolve(fetch)
    assert plan.files  # all() of nothing would pass (#2322 tests 7)
    assert all(f.url.startswith(_base(NEWEST)) for f in plan.files)


@pytest.mark.parametrize(
    "url",
    [
        "http://snowbreak-dl-akm.amazingseasuncdn.com/{b}/PC/updates",
        "https://snowbreak-dl-akm.amazingseasuncdn.com/{z}/PC/updates",
        "https://snowbreak-dl-akm.amazingseasuncdn.com/{b}/Android_ASTC/updates",
        "https://user:pw@snowbreak-dl-akm.amazingseasuncdn.com/{b}/PC/updates",
        "https://snowbreak-dl-akm.amazingseasuncdn.com/{b}/PC/updates?x=1",
    ],
)
def test_a_cdn_url_outside_the_branch_is_refused(url):
    """Only the branch's own https folder may be used, so a bad reply cannot redirect the
    whole install (#2119)."""
    other = "d" * 32
    reply = json.dumps({"urls": [url.format(b=NEWEST, z=other)]}).encode()
    fetch = Fetch(
        {
            INDEX: _index(),
            _manifest(NEWEST): _head("3.6.0.186"),
            _cdn_json(NEWEST): reply,
        }
    )
    plan = snowbreak.resolve(fetch)
    assert plan.files  # all() of nothing would pass (#2322 tests 7)
    assert all(f.url.startswith(_base(NEWEST)) for f in plan.files)


def test_the_diff_rows_still_come_through_the_discovered_branch():
    """Neighbouring case: the #1963 patch rows are built from the same manifest."""
    fetch = Fetch(_standard({NEWEST: "3.6.0.186"}))
    plan = snowbreak.resolve(fetch)
    rows = plan.extra.get(lastdiff.EXTRA_KEY)
    diff_paks = [p for p in json.loads(MANIFEST)["paks"] if p.get("diff") and p.get("base")]
    assert rows and len(rows) == len(diff_paks)
    assert rows[0].patch.url.startswith(_base(NEWEST) + "assets/")


def test_no_known_branch_answering_is_still_a_clear_error(monkeypatch):
    monkeypatch.setattr(snowbreak, "BRANCHES", ("a" * 32,))
    fetch = Fetch({INDEX: _index()})
    with pytest.raises(dd.DirectError, match="no known download branch"):
        snowbreak.resolve(fetch)


def test_branch_versions_are_remembered_between_checks_on_the_real_fetch(monkeypatch):
    """Old release lines never change, so a second check probes no branch head again."""
    fetch = Fetch(_standard({NEWEST: "3.6.0.186"}))
    monkeypatch.setattr(snowbreak, "default_fetch", fetch)
    monkeypatch.setattr(snowbreak, "_BRANCH_VERSIONS", {})
    snowbreak.resolve()
    first = sum("Range" in headers for _url, headers in fetch.calls)
    assert first >= 1
    fetch.calls.clear()
    plan = snowbreak.resolve()
    assert plan.version == "3.6.0.186"
    probed = [url for url, headers in fetch.calls if "Range" in headers]
    assert _manifest(NEWEST) not in probed
    # A folder with no manifest yet is asked again: a new line can appear there.
    assert len(probed) == first - 1
    assert fetch.calls[0][0] == INDEX


def test_a_passed_fetch_never_uses_or_fills_the_remembered_versions(monkeypatch):
    monkeypatch.setattr(snowbreak, "_BRANCH_VERSIONS", {NEWEST: (9, 9)})
    fetch = Fetch(_standard({NEWEST: "3.6.0.186"}))
    snowbreak.resolve(fetch)
    assert any("Range" in headers for _url, headers in fetch.calls)
    assert snowbreak._BRANCH_VERSIONS == {NEWEST: (9, 9)}
