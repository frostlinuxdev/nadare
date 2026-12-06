# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2197: Nadare installs ZZZ's content packages, so the game skips its ~22 GB first download.

ZZZ's Sophon build lists, beside ``game`` and the voice packs, one manifest per content package
(story chapters, cutscene videos), each named by a numeric ``matching_field``. The game's own
first-run download fetches exactly these files, and accepts them when they are already in place
(checked on a real install, 12-03). A full ZZZ plan holds every one of them; a profile can turn
them off, and then the game downloads them itself as before. Other HoYo games have none.
Offline: fixtures only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe
from test_hoyo_voice_packs_1946 import _fetch

from nadare.backends.direct import ZenlessBackend
from nadare.core import directdl as dd
from nadare.core.backends import get
from nadare.core.sources import hoyo

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"
OPTION_KEY = "zzz_content_packs"


def _pack_fields() -> list[str]:
    build = json.loads((FIXTURES / "hoyo_getBuild_zzz.json").read_text())["data"]
    return sorted(m["matching_field"] for m in build["manifests"] if m["matching_field"].isdigit())


def _packs(plan) -> list[str]:
    return [p.name.split("-pack-", 1)[1] for p in plan.sophon if "-pack-" in p.name]


def test_a_full_zzz_plan_holds_every_content_package():
    plan = hoyo.resolve("nap_global", _fetch("nap_global"))
    assert sorted(_packs(plan)) == _pack_fields()
    assert len(_pack_fields()) == 111


def test_turned_off_the_plan_has_no_content_package_and_the_rest_is_unchanged():
    on = hoyo.resolve("nap_global", _fetch("nap_global"))
    off = hoyo.resolve("nap_global", _fetch("nap_global"), content_packs=False)
    assert _packs(off) == []
    assert [p.name for p in on.sophon if "-pack-" not in p.name] == [p.name for p in off.sophon]


def test_the_game_package_comes_first_and_the_voice_packs_last():
    names = [p.name for p in hoyo.resolve("nap_global", _fetch("nap_global")).sophon]
    assert names[0] == "zzz-" + hoyo.resolve("nap_global", _fetch("nap_global")).version
    first_pack = next(i for i, n in enumerate(names) if "-pack-" in n)
    last_pack = max(i for i, n in enumerate(names) if "-pack-" in n)
    assert all("-audio-" not in n for n in names[first_pack : last_pack + 1])
    assert all("-audio-" in n for n in names[last_pack + 1 :])


def test_each_package_replaces_only_its_own_earlier_versions():
    plan = hoyo.resolve("nap_global", _fetch("nap_global"))
    pack = next(p for p in plan.sophon if p.name.endswith("-pack-10108"))
    assert re.fullmatch(pack.supersedes, "zzz-3.3.0-pack-10108")
    assert not re.fullmatch(pack.supersedes, "zzz-3.3.0-pack-101080")
    assert not re.fullmatch(pack.supersedes, "zzz-3.3.0-pack-10109")
    assert not re.fullmatch(pack.supersedes, "zzz-3.3.0")
    assert not re.fullmatch(pack.supersedes, "zzz-3.3.0-audio-en-us")
    game = plan.sophon[0]
    assert not re.fullmatch(game.supersedes, "zzz-3.3.0-pack-10108")


@pytest.mark.parametrize("biz", ["hk4e_global", "hkrpg_global"])
def test_other_hoyo_games_have_no_content_packages(biz):
    assert _packs(hoyo.resolve(biz, _fetch(biz))) == []


def test_zzz_offers_the_switch_on_by_default():
    option = {o.key: o for o in get("direct-zzz").options}[OPTION_KEY]
    assert option.kind == "bool"
    assert option.default is True


@pytest.mark.parametrize("kind", ["direct-genshin", "direct-hsr", "direct-hi3"])
def test_other_games_do_not_offer_the_switch(kind):
    assert OPTION_KEY not in {o.key for o in get(kind).options}


def test_on_asks_for_nothing_new(tmp_path):
    """The default adds no plan argument, so a predownload receipt's choice key is unchanged."""
    for profile in ({"title": "t"}, {"title": "t", OPTION_KEY: True}):
        assert ZenlessBackend(make_context(tmp_path, "direct-zzz", profile)).plan_kwargs() == {}


def test_off_reaches_the_plan_and_the_predownload(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        hoyo, "resolve", lambda b, fetch=None, **kw: seen.append(("plan", kw)) or _stub()
    )
    monkeypatch.setattr(
        hoyo, "resolve_predownload", lambda b, fetch=None, **kw: seen.append(("pre", kw)) or None
    )
    profile = {"title": "t", OPTION_KEY: False, "hoyo_voices": ["ja-jp"]}
    backend = ZenlessBackend(make_context(tmp_path, "direct-zzz", profile))
    backend.plan()
    type(backend).predownload_factory(None, **backend.plan_kwargs())
    want = {"languages": ("ja-jp",), "content_packs": False}
    assert seen == [("plan", want), ("pre", want)]


def _stub() -> dd.Plan:
    return dd.Plan("zzz", "1.0.0", exe="x.exe")


def test_existing_install_without_content_pack_key_passes_verify(tmp_path, monkeypatch):
    """#2265: a pre-#2197 ZZZ install has no pack-* receipts and must pass Verify."""
    install_dir = tmp_path / "ZenlessZoneZero"
    install_dir.mkdir()
    write_exe(install_dir / "ZenlessZoneZero.exe")

    build = json.loads((FIXTURES / "hoyo_getBuild_zzz.json").read_text())["data"]
    branches = json.loads((FIXTURES / "hoyo_getGameBranches_zzz.json").read_text())["data"]
    version = branches["game_branches"][0]["main"]["tag"]

    state_dir = install_dir / dd.STATE_DIR
    state_dir.mkdir()
    for entry in build["manifests"]:
        field = entry["matching_field"]
        if field == "game":
            name = f"zzz-{version}"
        elif field == "en-us" or field.startswith("en-us-"):
            name = f"zzz-{version}-audio-{field}"
        else:
            continue
        (state_dir / f"sophon-{name}.done").write_text(entry["manifest"]["id"])

    real_resolve = hoyo.resolve
    monkeypatch.setattr(
        hoyo,
        "resolve",
        lambda biz, fetch=None, **kw: real_resolve(
            biz, _fetch("nap_global") if fetch is None else fetch, **kw
        ),
    )
    backend = ZenlessBackend(
        make_context(tmp_path, "direct-zzz", {"install_dir": str(install_dir)})
    )
    (backend.prefix() / "drive_c").mkdir(parents=True)
    backend._write_version_file(version, "zzz")
    assert backend.plan_kwargs() == {"content_packs": False}
    result = backend.verify(quick=True)
    assert result["verified"] is True
    assert result["checks"]["files"] is True


def test_new_install_explicit_opt_in_and_pack_install_keep_content_packs_on(tmp_path):
    """#2265: new installs, explicit opt-in, and installs with pack-* receipts keep packs on."""
    # New install (no version record) keeps default on.
    fresh_dir = tmp_path / "fresh"
    fresh = ZenlessBackend(
        make_context(tmp_path / "c1", "direct-zzz", {"install_dir": str(fresh_dir)})
    )
    assert fresh.plan_kwargs() == {}

    # Existing pre-#2197 install where the player explicitly turns packs on.
    opt_in_dir = tmp_path / "opt-in"
    opt_in_dir.mkdir()
    opt_in = ZenlessBackend(
        make_context(
            tmp_path / "c2",
            "direct-zzz",
            {"install_dir": str(opt_in_dir), OPTION_KEY: True},
        )
    )
    opt_in._write_version_file("3.4.0", "zzz")
    assert opt_in.plan_kwargs() == {}

    # Existing #2197 install (has a pack-* receipt, key still unset) keeps packs on.
    with_packs_dir = tmp_path / "with-packs"
    (with_packs_dir / dd.STATE_DIR).mkdir(parents=True)
    (with_packs_dir / dd.STATE_DIR / "sophon-zzz-3.4.0-pack-10108.done").write_text("id")
    with_packs = ZenlessBackend(
        make_context(tmp_path / "c3", "direct-zzz", {"install_dir": str(with_packs_dir)})
    )
    with_packs._write_version_file("3.4.0", "zzz")
    assert with_packs.plan_kwargs() == {}
