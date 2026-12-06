# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#1946: HoYo voice packs are a chosen set per game, and the game is told which are installed.

Genshin, Star Rail and ZZZ ship one Sophon audio manifest per voice language. A profile picks
any non-empty set of zh-cn, en-us, ja-jp and ko-kr (default: en-us alone, as before). The plan
holds exactly the chosen packs; a dropped language's files go on the next sync (never a file
another package still owns); and after a sync the game's own language list names exactly the
installed packs, one name per line with CRLF, as the publisher's Windows launcher writes it.
Honkai Impact 3rd has no voice packs and no list. Offline: fixtures and fake packages only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import winegame as wg
from nadare.backends.direct import (
    GenshinBackend,
    PetitPlanetBackend,
    StarRailBackend,
    ZenlessBackend,
)
from nadare.core import directdl as dd
from nadare.core import hoyovoices, sophon
from nadare.core.backends import BackendError, get
from nadare.core.sources import hoyo

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"
GAMES = {
    # biz: (fixture name, game id, game tag)
    "hk4e_global": ("genshin", "gopR6Cufr3", "genshin"),
    "hkrpg_global": ("hsr", "4ziysqXOQ8", "hsr"),
    "nap_global": ("zzz", "U5hbdsT9W7", "zzz"),
    "hyg_global": ("petit_planet", "viiywh5G2H", "petit-planet"),
}
VOICED = list(GAMES)


class FakeFetch:
    def __init__(self, routes):
        self.routes = routes

    def __call__(self, url, headers=None):
        if url not in self.routes:
            raise AssertionError(f"unexpected fetch: {url}")
        return self.routes[url]


def _fetch(biz: str, *, drop: tuple[str, ...] = ()) -> FakeFetch:
    name, game_id, _tag = GAMES[biz]
    branches = json.loads((FIXTURES / f"hoyo_getGameBranches_{name}.json").read_text())
    build = json.loads((FIXTURES / f"hoyo_getBuild_{name}.json").read_text())
    build["data"]["manifests"] = [
        m for m in build["data"]["manifests"] if m["matching_field"] not in drop
    ]
    main = branches["data"]["game_branches"][0]["main"]
    return FakeFetch(
        {
            "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
            f"?launcher_id=VYTpXlbWo8&game_ids%5B%5D={game_id}": json.dumps(branches).encode(),
            "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild?"
            f"branch=main&package_id={main['package_id']}&password={main['password']}": (
                json.dumps(build).encode()
            ),
        }
    )


def _audio(plan) -> list[str]:
    """The voice languages a plan installs, from its package names."""
    return [p.name.split("-audio-", 1)[1] for p in plan.sophon if "-audio-" in p.name]


# ---- the plan ------------------------------------------------------------------------------
@pytest.mark.parametrize("biz", VOICED)
def test_the_default_plan_is_todays_en_us_plan(biz):
    today = hoyo.resolve(biz, _fetch(biz), language="en-us")
    default = hoyo.resolve(biz, _fetch(biz))
    assert default == today
    assert [p.name for p in default.sophon] == [p.name for p in today.sophon]
    assert _audio(default) == ["en-us"]


@pytest.mark.parametrize("biz", VOICED)
def test_one_chosen_language_is_the_only_voice_pack(biz):
    plan = hoyo.resolve(biz, _fetch(biz), languages=["ja-jp"])
    assert _audio(plan) == ["ja-jp"]
    assert plan.sophon[0].name == f"{GAMES[biz][2]}-{plan.version}"  # the game comes first


@pytest.mark.parametrize("biz", VOICED)
def test_two_chosen_languages_are_both_fetched_in_a_fixed_order(biz):
    plan = hoyo.resolve(biz, _fetch(biz), languages=["ko-kr", "en-us"])
    assert _audio(plan) == ["en-us", "ko-kr"]
    tag = GAMES[biz][2]
    by_name = {p.name: p for p in plan.sophon}
    import re

    assert by_name[f"{tag}-{plan.version}-audio-ko-kr"].supersedes == (
        rf"{re.escape(tag)}-[^-/]+-audio-ko\-kr"
    )


@pytest.mark.parametrize("biz", VOICED)
def test_a_changed_set_changes_the_plan_and_what_it_retires(biz):
    tag = GAMES[biz][2]
    before = hoyo.resolve(biz, _fetch(biz), languages=["en-us", "ja-jp"])
    after = hoyo.resolve(biz, _fetch(biz), languages=["ja-jp"])
    assert _audio(before) == ["en-us", "ja-jp"] and _audio(after) == ["ja-jp"]
    import re

    assert re.fullmatch(after.retire_sophon, f"{tag}-4.0.0-audio-en-us")
    assert not re.fullmatch(after.retire_sophon, f"{tag}-4.0.0-audio-ja-jp")
    assert not re.fullmatch(after.retire_sophon, f"{tag}-4.0.0")


def test_the_default_plan_retires_only_languages_nadare_never_installed():
    import re

    plan = hoyo.resolve("nap_global", _fetch("nap_global"))
    assert not re.fullmatch(plan.retire_sophon, "zzz-3.3.0-audio-en-us")
    assert not re.fullmatch(plan.retire_sophon, "zzz-3.3.0-audio-en-us-10100")
    assert re.fullmatch(plan.retire_sophon, "zzz-3.3.0-audio-ja-jp-10100")


def test_all_four_languages_retire_nothing():
    plan = hoyo.resolve("hk4e_global", _fetch("hk4e_global"), languages=hoyovoices.LANGUAGES)
    assert _audio(plan) == ["zh-cn", "en-us", "ja-jp", "ko-kr"]
    assert plan.retire_sophon == ""


@pytest.mark.parametrize("biz", VOICED)
@pytest.mark.parametrize("languages", [[], ["fr-fr"], ""])
def test_an_empty_set_is_refused(biz, languages):
    with pytest.raises(dd.DirectError, match="voice language"):
        hoyo.resolve(biz, _fetch(biz), languages=languages)


def test_a_chosen_language_the_publisher_does_not_offer_is_refused():
    with pytest.raises(dd.DirectError, match="ko-kr"):
        hoyo.resolve(
            "hkrpg_global", _fetch("hkrpg_global", drop=("ko-kr",)), languages=["en-us", "ko-kr"]
        )


def test_hi3_has_no_voice_packs_whatever_the_set():
    plan_fetch = _hi3_fetch()
    plan = hoyo.resolve("bh3_global", plan_fetch, languages=["ja-jp", "ko-kr"])
    assert [p.name for p in plan.sophon] == ["hi3-9.1.0", "hi3-9.1.0-asb"]
    assert plan.retire_sophon == ""


def _hi3_fetch() -> FakeFetch:
    branches = json.loads((FIXTURES / "hoyo_getGameBranches_hi3.json").read_text())
    build = json.loads((FIXTURES / "hoyo_getBuild_hi3.json").read_text())
    main = branches["data"]["game_branches"][0]["main"]
    return FakeFetch(
        {
            "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
            "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=5TIVvvcwtM": json.dumps(branches).encode(),
            "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild?"
            f"branch=main&package_id={main['package_id']}&password={main['password']}": (
                json.dumps(build).encode()
            ),
        }
    )


# ---- the setting ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value,expected",
    [
        (None, ("en-us",)),
        (["ja-jp"], ("ja-jp",)),
        (["ko-kr", "zh-cn", "ko-kr"], ("zh-cn", "ko-kr")),
        ("ja-jp, en-us", ("en-us", "ja-jp")),
        (["JA-JP", "fr-fr"], ("ja-jp",)),
        ([], ()),
        (["fr-fr"], ()),
        (7, ()),
    ],
)
def test_the_saved_value_reads_as_a_set_in_a_fixed_order(value, expected):
    assert hoyovoices.chosen(value) == expected


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr(wg.vcredist, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(wg.runners, "installed_pinned", lambda family="dwproton": None)


BACKENDS = [
    (GenshinBackend, "direct-genshin", "hk4e_global"),
    (StarRailBackend, "direct-hsr", "hkrpg_global"),
    (ZenlessBackend, "direct-zzz", "nap_global"),
    (PetitPlanetBackend, "direct-petit-planet", "hyg_global"),
]


@pytest.mark.parametrize("cls,kind,biz", BACKENDS)
def test_each_voiced_game_offers_the_setting_with_en_us_as_default(cls, kind, biz):
    option = {o.key: o for o in get(kind).options}[hoyovoices.OPTION_KEY]
    assert option.kind == "multichoice"
    assert tuple(option.default) == ("en-us",)
    assert [value for _label, value in option.choices] == list(hoyovoices.LANGUAGES)


def test_hi3_offers_no_voice_setting():
    assert hoyovoices.OPTION_KEY not in {o.key for o in get("direct-hi3").options}


@pytest.mark.parametrize("cls,kind,biz", BACKENDS)
def test_the_default_asks_for_nothing_new(cls, kind, biz, tmp_path):
    """Today's plan arguments (none), so a predownload receipt stays valid after the upgrade."""
    backend = cls(make_context(tmp_path, kind, {"title": "t"}))
    assert backend.plan_kwargs() == {}
    backend = cls(make_context(tmp_path, kind, {"title": "t", "hoyo_voices": ["en-us"]}))
    assert backend.plan_kwargs() == {}


@pytest.mark.parametrize("cls,kind,biz", BACKENDS)
def test_a_chosen_set_reaches_the_plan_and_the_predownload(cls, kind, biz, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        hoyo, "resolve", lambda b, fetch=None, **kw: seen.append(("plan", b, kw)) or _stub(b)
    )
    monkeypatch.setattr(
        hoyo,
        "resolve_predownload",
        lambda b, fetch=None, **kw: seen.append(("pre", b, kw)) or None,
    )
    profile = {"title": "t", "hoyo_voices": ["ja-jp", "en-us"]}
    backend = cls(make_context(tmp_path, kind, profile))
    backend.plan()
    type(backend).predownload_factory(None, **backend.plan_kwargs())
    assert seen == [
        ("plan", biz, {"languages": ("en-us", "ja-jp")}),
        ("pre", biz, {"languages": ("en-us", "ja-jp")}),
    ]


def _stub(biz: str) -> dd.Plan:
    return dd.Plan(GAMES[biz][2], "1.0.0", exe="x.exe")


@pytest.mark.parametrize("cls,kind,biz", BACKENDS)
@pytest.mark.parametrize("saved", [[], ["fr-fr"]])
def test_an_empty_saved_set_is_refused_before_anything_is_fetched(
    cls, kind, biz, saved, tmp_path, monkeypatch
):
    monkeypatch.setattr(hoyo, "resolve", lambda *a, **k: pytest.fail("fetched"))
    backend = cls(make_context(tmp_path, kind, {"title": "t", "hoyo_voices": saved}))
    with pytest.raises(BackendError, match="voice language"):
        backend.plan()


# ---- dropping a language removes its files, never shared ones --------------------------------
def _ledger(root: Path, name: str, paths: list[str]) -> None:
    state = root / sophon.STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    (state / f"sophon-{name}.files").write_text("".join(f"{p}\n" for p in paths))
    (state / f"sophon-{name}.done").write_text("m")
    for relative in paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
    old = 1_000_000_000
    for path in [*state.iterdir(), *(root / p for p in paths)]:
        os.utime(path, (old, old))


def test_a_dropped_language_is_removed_and_shared_files_are_kept(tmp_path):
    _ledger(tmp_path, "zzz-3.3.0", ["ZenlessZoneZero.exe", "Data/shared.pck"])
    _ledger(tmp_path, "zzz-3.3.0-audio-en-us", ["Audio/En/a.pck", "Data/shared.pck"])
    _ledger(tmp_path, "zzz-3.3.0-audio-ja-jp", ["Audio/Jp/a.pck", "Audio/Jp/b.pck"])
    _ledger(tmp_path, "zzz-3.3.0-audio-ja-jp-10100", ["Audio/Jp/c.pck", "Data/shared.pck"])

    retired = sophon.retire_packages(
        tmp_path, r"zzz-[^-/]+-audio-(?:ja\-jp)(?:-.+)?", {"zzz-3.3.0", "zzz-3.3.0-audio-en-us"}
    )

    assert sorted(retired) == ["zzz-3.3.0-audio-ja-jp", "zzz-3.3.0-audio-ja-jp-10100"]
    assert not (tmp_path / "Audio" / "Jp").exists()  # emptied folders go too
    assert (tmp_path / "Data" / "shared.pck").is_file()
    assert (tmp_path / "Audio" / "En" / "a.pck").is_file()
    state = sorted(p.name for p in (tmp_path / sophon.STATE_DIR).iterdir())
    assert state == [
        "sophon-zzz-3.3.0-audio-en-us.done",
        "sophon-zzz-3.3.0-audio-en-us.files",
        "sophon-zzz-3.3.0.done",
        "sophon-zzz-3.3.0.files",
    ]


def test_a_package_in_the_plan_is_never_retired(tmp_path):
    _ledger(tmp_path, "zzz-3.3.0-audio-ja-jp", ["Audio/Jp/a.pck"])
    assert (
        sophon.retire_packages(tmp_path, r"zzz-[^-/]+-audio-ja\-jp", {"zzz-3.3.0-audio-ja-jp"})
        == []
    )
    assert (tmp_path / "Audio" / "Jp" / "a.pck").is_file()


def test_an_unreadable_receipt_keeps_every_file(tmp_path):
    _ledger(tmp_path, "zzz-3.3.0-audio-ja-jp", ["Audio/Jp/a.pck"])
    _ledger(tmp_path, "zzz-3.3.0", ["game.exe"])
    (tmp_path / sophon.STATE_DIR / "sophon-zzz-3.3.0.files").write_bytes(b"\xff\xfe bad")
    assert sophon.retire_packages(tmp_path, r"zzz-[^-/]+-audio-ja\-jp", set()) == []
    assert (tmp_path / "Audio" / "Jp" / "a.pck").is_file()
    assert (tmp_path / sophon.STATE_DIR / "sophon-zzz-3.3.0-audio-ja-jp.files").is_file()


def test_a_file_changed_after_the_install_is_kept(tmp_path):
    _ledger(tmp_path, "zzz-3.3.0-audio-ja-jp", ["Audio/Jp/a.pck", "Audio/Jp/b.pck"])
    (tmp_path / "Audio" / "Jp" / "b.pck").write_bytes(b"mod")  # touched now
    sophon.retire_packages(tmp_path, r"zzz-[^-/]+-audio-ja\-jp", set())
    assert not (tmp_path / "Audio" / "Jp" / "a.pck").exists()
    assert (tmp_path / "Audio" / "Jp" / "b.pck").read_bytes() == b"mod"


def test_the_sync_retires_what_the_plan_no_longer_holds(tmp_path, monkeypatch):
    installed = []
    monkeypatch.setattr(sophon, "sync_package", lambda pkg, root, **kw: installed.append(pkg.name))
    _ledger(tmp_path, "zzz-3.3.0-audio-ja-jp", ["Audio/Jp/a.pck"])
    _ledger(tmp_path, "zzz-3.3.0-audio-en-us", ["Audio/En/a.pck"])
    package = sophon.SophonPackage("zzz-3.3.0-audio-en-us", "https://x/m", "https://x/c", "m", 1)
    plan = dd.Plan(
        "zzz", "3.3.0", sophon=(package,), retire_sophon=r"zzz-[^-/]+-audio-(?:ja\-jp)(?:-.+)?"
    )
    dd.sync(plan, tmp_path)
    assert installed == ["zzz-3.3.0-audio-en-us"]
    assert not (tmp_path / "Audio" / "Jp" / "a.pck").exists()
    assert (tmp_path / "Audio" / "En" / "a.pck").is_file()


def test_a_failed_sync_retires_nothing(tmp_path, monkeypatch):
    def broken(pkg, root, **kw):
        raise sophon.SophonError("network")

    monkeypatch.setattr(sophon, "sync_package", broken)
    _ledger(tmp_path, "zzz-3.3.0-audio-ja-jp", ["Audio/Jp/a.pck"])
    package = sophon.SophonPackage("zzz-3.3.0-audio-en-us", "https://x/m", "https://x/c", "m", 1)
    plan = dd.Plan("zzz", "3.3.0", sophon=(package,), retire_sophon=r"zzz-[^-/]+-audio-ja\-jp")
    with pytest.raises(dd.DirectError):
        dd.sync(plan, tmp_path)
    assert (tmp_path / "Audio" / "Jp" / "a.pck").is_file()


# ---- the game's language list ----------------------------------------------------------------
LIST_FILES = {
    "genshin": "GenshinImpact_Data/Persistent/audio_lang_14",
    "hsr": "StarRail_Data/Persistent/AudioLaucherRecord.txt",
    "zzz": "ZenlessZoneZero_Data/Persistent/audio_lang_launcher",
    "petit-planet": "PetitPlanet_Data/Persistent/audio_lang",
}


@pytest.mark.parametrize("tag", sorted(LIST_FILES))
def test_the_list_names_the_installed_packs_with_crlf(tag, tmp_path):
    assert hoyovoices.list_file(tag) == LIST_FILES[tag]
    assert hoyovoices.write_list(tmp_path, tag, ["ja-jp", "en-us"]) is True
    raw = (tmp_path / LIST_FILES[tag]).read_bytes()
    assert raw == b"English(US)\r\nJapanese\r\n"


@pytest.mark.parametrize("tag", sorted(LIST_FILES))
def test_a_pack_nadare_listed_and_no_longer_installs_leaves_the_list(tag, tmp_path):
    """Names Nadare wrote for packs it has since dropped go, and so do unreadable lines."""
    hoyovoices.write_list(tmp_path, tag, ["zh-cn", "ja-jp"])
    path = tmp_path / LIST_FILES[tag]
    path.write_bytes(b"\xef\xbb\xbfJapanese\nChinese\r\nSomething else\n")
    hoyovoices.write_list(tmp_path, tag, ["ko-kr"])
    assert path.read_bytes() == b"Korean\r\n"


@pytest.mark.parametrize("tag", sorted(LIST_FILES))
def test_a_pack_the_game_listed_itself_stays_listed(tag, tmp_path):
    """A dub downloaded in the game or by the official launcher is not Nadare's to unlist (#2257).

    Nadare holds no receipt for it, so it never deletes its files; dropping its name would make
    the game treat them as missing and fetch the whole dub again.
    """
    path = tmp_path / LIST_FILES[tag]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"English(US)\r\nJapanese\r\n")
    assert hoyovoices.write_list(tmp_path, tag, ["en-us"]) is False
    assert path.read_bytes() == b"English(US)\r\nJapanese\r\n"
    # English is Nadare's from the first sync on: switching to Korean drops it, not Japanese.
    hoyovoices.write_list(tmp_path, tag, ["ko-kr"])
    assert path.read_bytes() == b"Japanese\r\nKorean\r\n"


@pytest.mark.parametrize("tag", sorted(LIST_FILES))
def test_a_game_added_pack_is_kept_after_nadare_wrote_the_list(tag, tmp_path):
    """Nadare installs English; the player then fetches Japanese in the game (#2257)."""
    hoyovoices.write_list(tmp_path, tag, ["en-us"])
    path = tmp_path / LIST_FILES[tag]
    path.write_bytes(b"English(US)\r\nJapanese\r\n")
    hoyovoices.write_list(tmp_path, tag, ["en-us"])
    assert path.read_bytes() == b"English(US)\r\nJapanese\r\n"
    # Once the player picks Japanese in Nadare and drops it again, Nadare removed its files.
    hoyovoices.write_list(tmp_path, tag, ["en-us", "ja-jp"])
    hoyovoices.write_list(tmp_path, tag, ["en-us"])
    assert path.read_bytes() == b"English(US)\r\n"


def test_every_language_has_the_launchers_name(tmp_path):
    hoyovoices.write_list(tmp_path, "genshin", hoyovoices.LANGUAGES)
    assert (tmp_path / LIST_FILES["genshin"]).read_bytes().decode().split("\r\n") == [
        "Chinese",
        "English(US)",
        "Japanese",
        "Korean",
        "",
    ]


def test_an_unchanged_list_is_not_rewritten(tmp_path):
    hoyovoices.write_list(tmp_path, "hsr", ["en-us"])
    path = tmp_path / LIST_FILES["hsr"]
    os.utime(path, (1, 1))
    assert hoyovoices.write_list(tmp_path, "hsr", ["en-us"]) is False
    assert path.stat().st_mtime == 1


def test_a_link_at_the_list_is_replaced_not_followed(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    path = tmp_path / "game" / LIST_FILES["zzz"]
    path.parent.mkdir(parents=True)
    path.symlink_to(outside)
    hoyovoices.write_list(tmp_path / "game", "zzz", ["en-us"])
    assert outside.read_text() == "keep"
    assert not path.is_symlink() and path.read_bytes() == b"English(US)\r\n"


def test_hi3_and_unknown_games_get_no_list(tmp_path):
    assert hoyovoices.list_file("hi3") is None
    game = tmp_path / "game"
    game.mkdir()
    assert hoyovoices.write_list(game, "hi3", ["en-us"]) is False
    assert hoyovoices.write_list(game, "unknown", ["en-us"]) is False
    assert list(game.iterdir()) == []


def test_an_empty_set_never_writes_an_empty_list(tmp_path):
    assert hoyovoices.write_list(tmp_path, "genshin", []) is False
    assert not (tmp_path / LIST_FILES["genshin"]).exists()


@pytest.mark.parametrize("cls,kind,biz", BACKENDS)
def test_a_finished_sync_tells_the_game_which_packs_are_installed(cls, kind, biz, tmp_path):
    backend = cls(make_context(tmp_path, kind, {"title": "t", "hoyo_voices": ["ko-kr", "ja-jp"]}))
    write_exe(backend.direct_target(), "MZ")
    tag = GAMES[biz][2]
    packages = tuple(
        sophon.SophonPackage(name, "https://x/m", "https://x/c", "m", 1)
        for name in (f"{tag}-1.0.0", f"{tag}-1.0.0-audio-ja-jp", f"{tag}-1.0.0-audio-ko-kr")
    )
    backend._record_synced_version(dd.Plan(tag, "1.0.0", exe="x.exe", sophon=packages))
    raw = (backend.install_dir() / LIST_FILES[tag]).read_bytes()
    assert raw == b"Japanese\r\nKorean\r\n"


def test_installed_voices_reads_the_plan_packages():
    names = ("zzz-1.0", "zzz-1.0-audio-en-us-10100", "zzz-1.0-audio-en-us", "zzz-1.0-audio-ja-jp")
    plan = dd.Plan(
        "zzz",
        "1.0",
        sophon=tuple(sophon.SophonPackage(n, "https://x/m", "https://x/c", "m", 1) for n in names),
    )
    assert hoyovoices.installed(plan) == ("en-us", "ja-jp")


def test_installed_skips_a_package_without_a_name():
    """A plan entry with no name is not a voice pack; reading the plan must not raise (#1946)."""
    from types import SimpleNamespace

    nameless, voice = SimpleNamespace(size=1), SimpleNamespace(name="game-audio-ja-jp")
    plan = SimpleNamespace(sophon=(nameless, voice))
    assert hoyovoices.installed(plan) == ("ja-jp",)


def test_failed_list_write_does_not_orphan_retired_voice(tmp_path, monkeypatch):
    """If writing the game's list fails, Nadare's record is not shrunk ahead of it (#2269)."""
    from nadare.core import atomicfile

    hoyovoices.write_list(tmp_path, "genshin", ["en-us", "ja-jp"])
    list_path = tmp_path / LIST_FILES["genshin"]
    real_write = atomicfile.write

    def fail_on_list(target, *args, **kwargs):
        if target == list_path:
            raise PermissionError("read-only")
        return real_write(target, *args, **kwargs)

    monkeypatch.setattr(atomicfile, "write", fail_on_list)
    with pytest.raises(PermissionError):
        hoyovoices.write_list(tmp_path, "genshin", ["en-us"])

    monkeypatch.setattr(atomicfile, "write", real_write)
    hoyovoices.write_list(tmp_path, "genshin", ["en-us"])
    assert list_path.read_bytes() == b"English(US)\r\n"


def test_matching_list_still_updates_record_without_rewriting_list(tmp_path):
    """When the list already matches, write_list returns False yet writes the record (#2269)."""
    list_path = tmp_path / LIST_FILES["genshin"]
    list_path.parent.mkdir(parents=True)
    list_path.write_bytes(b"English(US)\r\n")
    os.utime(list_path, (1, 1))

    assert hoyovoices.write_list(tmp_path, "genshin", ["en-us"]) is False
    assert list_path.stat().st_mtime == 1
    assert (tmp_path / ".nadare" / "voice-list-genshin").read_bytes() == b"en-us\n"


def test_pre_2257_install_drops_voice_with_sophon_receipt(tmp_path):
    """With no voice-list record, languages with Sophon receipts count as Nadare's (#2269)."""
    list_path = tmp_path / LIST_FILES["genshin"]
    list_path.parent.mkdir(parents=True)
    list_path.write_bytes(b"English(US)\r\nJapanese\r\n")
    _ledger(tmp_path, "genshin-5.5.0-audio-en-us", ["Audio/En/a.pck"])
    _ledger(tmp_path, "genshin-5.5.0-audio-ja-jp", ["Audio/Jp/a.pck"])

    assert hoyovoices.write_list(tmp_path, "genshin", ["en-us"]) is True
    assert list_path.read_bytes() == b"English(US)\r\n"


def test_pre_2257_sync_keeps_game_fetched_dub_without_receipt_and_drops_retired_receipt(
    tmp_path, monkeypatch
):
    """Pre-#2257 sync drops a retired Sophon voice and keeps a game-fetched dub (#2269)."""
    cls, kind, biz = BACKENDS[0]
    tag = GAMES[biz][2]
    backend = cls(make_context(tmp_path, kind, {"title": "t", "hoyo_voices": ["en-us"]}))
    install_dir = backend.install_dir()
    write_exe(backend.direct_target(), "MZ")

    list_path = install_dir / LIST_FILES[tag]
    list_path.parent.mkdir(parents=True, exist_ok=True)
    # English + Japanese installed by Nadare before #2257; Korean fetched in-game (no receipt).
    list_path.write_bytes(b"English(US)\r\nJapanese\r\nKorean\r\n")
    _ledger(install_dir, f"{tag}-1.0.0-audio-en-us", ["Audio/En/a.pck"])
    _ledger(install_dir, f"{tag}-1.0.0-audio-ja-jp", ["Audio/Jp/a.pck"])

    monkeypatch.setattr(sophon, "sync_package", lambda pkg, root, **kw: None)
    pkg = sophon.SophonPackage(f"{tag}-1.0.0-audio-en-us", "https://x/m", "https://x/c", "m", 1)
    plan = dd.Plan(
        tag,
        "1.0.0",
        exe=backend.direct_target().name,
        sophon=(pkg,),
        retire_sophon=rf"{tag}-[^-/]+-audio-(?:ja\-jp)(?:-.+)?",
    )
    monkeypatch.setattr(backend, "plan", lambda: plan)

    backend._sync_direct()
    assert not (install_dir / "Audio" / "Jp" / "a.pck").exists()
    assert list_path.read_bytes() == b"English(US)\r\nKorean\r\n"
