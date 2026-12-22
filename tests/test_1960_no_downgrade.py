# SPDX-License-Identifier: GPL-3.0-or-later
"""An index that went stale never takes an install back to an older version (#1960).

A WuWa profile with ``kuro_token`` set read the older single-list index, which said 3.7.1
while the bundle index said 3.8.0. With 3.8.0 installed, the page offered "Update to 3.7.1",
and the click downloaded about 85 GB and then removed the newer option packs.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from _backend_helpers import make_context, write_exe
from test_kuro_tiers import _fetch, _routes

from nadare.backends import arknights as ak
from nadare.backends import direct
from nadare.core import directdl as dd
from nadare.core.backends import BackendError
from nadare.core.gameversion import version_older
from nadare.core.sources import wuwa


@pytest.mark.parametrize(
    ("candidate", "installed"),
    [
        ("3.7.1", "3.8.0"),
        ("3.7.9", "3.8"),
        ("2.9.10", "2.10.0"),
        ("3.7.1", "3.8.0+hd-3.8.1"),
        ("3.7.1+hd-3.7.2", "3.8.0"),
        ("1.0+client-9", "1.1+client-2"),
        ("v1.2", "1.3"),
        ("1.2 (345)", "1.3 (400)"),  # a build number in brackets (#2622)
    ],
)
def test_an_older_version_is_recognised(candidate, installed):
    assert version_older(candidate, installed)


@pytest.mark.parametrize(
    ("candidate", "installed"),
    [
        ("3.8.0", "3.8.0"),
        ("3.8", "3.8.0"),
        ("3.8.1", "3.8.0"),
        ("3.10.0", "3.9.9"),
        # Same base: the suffix says a pack moved, which is never read as a downgrade.
        ("3.8.0+hd-3.8.1", "3.8.0"),
        ("3.8.0", "3.8.0+hd-3.8.1"),
        # Anything not a plain dotted number is not compared: the old != rule still applies.
        ("1.2-345", "1.3-400"),
        ("20261101", "abc"),
        ("", "3.8.0"),
        ("3.7.1", ""),
        (None, "3.8.0"),
    ],
)
def test_equal_newer_or_unreadable_is_not_older(candidate, installed):
    assert not version_older(candidate, installed)


# ---- WuWa: a token no longer pins the stale index ----------------------------------------


def _legacy_says(monkeypatch, version: str, calls: list | None = None):
    def legacy(**kw):
        if calls is not None:
            calls.append(kw)
        return dd.Plan(game_tag="wuwa", version=version, exe=wuwa.EXE)

    monkeypatch.setattr(wuwa.kuro, "resolve_with_tokens", legacy)


def test_a_token_with_hd_still_reads_the_bundle_index(monkeypatch):
    calls: list = []
    _legacy_says(monkeypatch, "3.7.1", calls)
    plan = wuwa.resolve(_fetch(_routes()), token="CUSTOMTOKEN", quality="hd")
    assert plan.version == "3.7.2"  # the bundle fixture's version, not the legacy 3.7.1
    assert calls == []


def test_a_token_is_still_used_when_the_bundle_index_is_gone(monkeypatch):
    calls: list = []
    _legacy_says(monkeypatch, "3.7.1", calls)
    plan = wuwa.resolve(_fetch({}), token="CUSTOMTOKEN", quality="hd")
    assert plan.version == "3.7.1"
    assert calls and calls[0]["token"] == "CUSTOMTOKEN"


def test_a_token_with_hd_predownload_reads_the_bundle_index(monkeypatch):
    calls: list = []
    _legacy_says(monkeypatch, "3.7.1", calls)
    wuwa.resolve_predownload(_fetch(_routes()), token="CUSTOMTOKEN", quality="hd")
    assert calls == []


def test_the_hint_no_longer_sends_people_to_kuro_token():
    assert "kuro_token" not in wuwa._HINT


# ---- every direct game: no downgrade offered, none performed ------------------------------


def _bd2(tmp_path, installed: str, plan_version: str):
    ctx = make_context(tmp_path, "direct-bd2", {"prefix": str(tmp_path / "pfx")})
    backend = direct.BrownDust2Backend(ctx)
    root = backend.install_dir()
    root.mkdir(parents=True)
    (root / "BrownDust II.exe").write_bytes(b"MZ")
    backend._write_version_file(installed, "bd2")
    plan = dd.Plan(game_tag="bd2", version=plan_version, exe="BrownDust II.exe")
    backend._load_manifest = lambda: plan
    return backend


def test_an_older_published_version_is_not_offered_as_an_update(tmp_path):
    backend = _bd2(tmp_path, "3.8.0", "3.7.1")
    backend._write_latest("3.7.1")
    extra, _version, _early = backend._direct_status_parts(backend.direct_target(), False)
    assert extra["update_available"] is False
    assert "latest_version" not in extra


def test_a_newer_published_version_is_still_offered(tmp_path):
    backend = _bd2(tmp_path, "3.7.1", "3.8.0")
    backend._write_latest("3.8.0")
    extra, _version, _early = backend._direct_status_parts(backend.direct_target(), False)
    assert extra["update_available"] is True
    assert extra["latest_version"] == "3.8.0"


def test_a_sync_refuses_an_older_plan_and_touches_nothing(tmp_path, monkeypatch):
    backend = _bd2(tmp_path, "3.8.0", "3.7.1")
    monkeypatch.setattr(dd, "sync", lambda *a, **k: pytest.fail("must not sync"))
    with pytest.raises(BackendError, match=r"3\.7\.1.*older.*3\.8\.0"):
        backend._sync_direct()
    assert not backend._install_incomplete()
    assert backend._read_version_file()["version"] == "3.8.0"


def test_an_older_predownload_is_not_offered(tmp_path):
    backend = _bd2(tmp_path, "3.8.0", "3.8.0")
    # BD2 has no predownload; the backend calls the class hook, so give a subclass one.
    backend.__class__ = type(
        "BD2WithPredownload",
        (direct.BrownDust2Backend,),
        {
            "predownload_factory": staticmethod(
                lambda fetch=None, **kw: dd.Plan(game_tag="bd2", version="3.7.1")
            )
        },
    )
    backend._refresh_predownload_state()
    state = backend._read_predownload_state()
    assert not state or not state.get("version")
    with pytest.raises(BackendError, match="no predownload"):
        backend.predownload()


def test_arknights_refuses_an_older_manifest(tmp_path):
    backend = ak.ArknightsBackend(make_context(tmp_path, ak.KIND, None, "ak"))
    write_exe(backend.direct_target(), "MZ")
    backend._write_version_file("2.5.0", "Arknights_EN")
    backend.plan = lambda: SimpleNamespace(version="2.4.9", game_tag="Arknights_EN")
    with pytest.raises(BackendError, match="older"):
        backend._sync_direct()
    assert not backend._install_incomplete()
