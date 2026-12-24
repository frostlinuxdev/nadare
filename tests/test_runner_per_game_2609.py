# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811
"""#2609: the signed ``runners.json`` may name a runner build for one game.

A game on the default runner uses its own entry, every other game stays on the family's
recommended build. A plain entry means "at least this build"; ``hold`` means exactly this build,
and may be older than the built-in pin for that game only. A runner the player chose is never
changed.
"""
from __future__ import annotations

import copy
import json
import types

import pytest
from test_runner_manifest import (  # noqa: F401 - ``feed`` is a fixture
    NEW,
    OLD,
    _row,
    _run_script,
    feed,
    make_runner,
)

from nadare.core import gamerunner, runnercleanup, runners

NEWER = "dwproton-11.0-24"
HELD = "dwproton-11.0-17"
KIND = "direct-wuwa"


def _game(feed, tag, *, kind=KIND, family="dwproton", **extra):
    feed["doc"].setdefault("games", {}).setdefault(kind, {})[family] = _row(tag, **extra)


def _bump(feed):
    feed["tick"]()
    feed["doc"]["epoch"] += 1


def _installed(tmp_path, version, name="game"):
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    (folder / ".nadare-version.json").write_text(json.dumps({"version": version}))
    return str(folder)


def _tag(profile, family="dwproton"):
    spec = gamerunner.spec_for(profile, family)
    return spec.tested[0] if spec else runners.pinned_tag(family)


# ---- which build a game gets ---------------------------------------------------------------


def test_only_the_named_game_moves_to_a_newer_entry(feed):
    feed["doc"]["runners"]["ge"] = _row("GE-Proton11-15")
    feed["doc"]["runners"].pop("dwproton")
    _game(feed, NEWER)
    feed["refresh"]()
    assert _tag({"backend": KIND}) == NEWER
    assert _tag({"backend": "direct-genshin"}) == OLD
    assert _tag({"backend": "wine"}) == OLD
    assert runners.pinned_tag("dwproton") == OLD


def test_an_entry_older_than_the_recommendation_is_ignored_without_hold(feed):
    _game(feed, "dwproton-11.0-21")
    feed["refresh"]()
    assert _tag({"backend": KIND}) == NEW


@pytest.mark.parametrize("tag", ["dwproton-11.0-21", HELD])
def test_hold_keeps_one_game_on_an_older_build_even_below_the_floor(feed, tag):
    _game(feed, tag, hold=True)
    feed["refresh"]()
    assert _tag({"backend": KIND}) == tag
    assert _tag({"backend": "direct-genshin"}) == NEW


def test_without_an_entry_no_extra_argument_is_passed(feed):
    feed["refresh"]()
    assert gamerunner.pin_args({"backend": KIND}, "dwproton") == {}


def test_an_entry_never_changes_the_family(feed):
    _game(feed, NEWER)
    feed["refresh"]()
    assert gamerunner.spec_for({"backend": KIND}, "ge") is None


@pytest.mark.parametrize(
    "version,expected",
    [("3.9.2", NEW), ("4.0", NEWER), ("4.0.0", NEWER), ("4.1.3", NEWER), ("odd", NEW)],
)
def test_the_entry_applies_from_a_game_version(feed, tmp_path, version, expected):
    _game(feed, NEWER, from_version="4.0")
    feed["refresh"]()
    assert _tag({"backend": KIND, "install_dir": _installed(tmp_path, version)}) == expected


def test_an_unknown_game_version_does_not_meet_a_limit(feed):
    _game(feed, NEWER, from_version="4.0")
    feed["refresh"]()
    assert _tag({"backend": KIND}) == NEW


@pytest.mark.parametrize(
    "extra", [{"min_nadare": "99.0"}, {"tested": {"yes": False, "date": "2026-11-19"}}]
)
def test_an_ineligible_entry_counts_as_absent(feed, extra):
    _game(feed, NEWER, **extra)
    feed["refresh"]()
    assert _tag({"backend": KIND}) == NEW


# ---- the signed file -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"sha256": "bad"},
        {"size": 0},
        {"tag": "../x"},
        {"hold": "yes"},
        {"from_version": "soon"},
        {"from_version": 4},
        {"file": "a/b.tar.xz"},
        {"tested": True},
    ],
)
def test_a_bad_entry_for_a_known_game_rejects_the_file(feed, extra):
    _game(feed, NEWER, **{k: v for k, v in extra.items() if k != "tag"})
    feed["doc"]["games"][KIND]["dwproton"].update(extra)
    assert feed["refresh"]() == []
    assert runners.pinned_tag("dwproton") == OLD
    assert _tag({"backend": KIND}) == OLD


@pytest.mark.parametrize("games", [[], {KIND: []}, {KIND: {"dwproton": 1}}])
def test_a_misshapen_games_part_rejects_the_file(feed, games):
    feed["doc"]["games"] = games
    assert feed["refresh"]() == []
    assert runners.pinned_tag("dwproton") == OLD


def test_unknown_games_and_families_are_skipped(feed):
    feed["doc"]["games"] = {"direct-future": 5, "wine": {"dwproton": 5}, KIND: {"steam": 5}}
    _game(feed, NEWER)
    feed["refresh"]()
    assert _tag({"backend": KIND}) == NEWER
    assert _tag({"backend": "wine"}) == NEW


@pytest.mark.parametrize("field,value", [("sha256", "f" * 64), ("size", 8)])
def test_one_tag_cannot_mean_two_builds(feed, field, value):
    _game(feed, NEW, **{field: value})
    assert feed["refresh"]() == []
    assert _tag({"backend": KIND}) == OLD


def test_an_entry_cannot_redefine_the_built_in_build(feed):
    _game(feed, OLD, hold=True)
    assert feed["refresh"]() == []


def test_a_later_file_cannot_repoint_an_accepted_game_build(feed):
    _game(feed, NEWER)
    feed["refresh"]()
    _bump(feed)
    feed["doc"]["games"][KIND]["dwproton"]["sha256"] = "f" * 64
    assert feed["refresh"]() == []
    assert gamerunner.spec_for({"backend": KIND}, "dwproton").tested[1] != "f" * 64


def test_moving_an_entry_back_needs_the_previous_tag(feed):
    _game(feed, NEWER)
    feed["refresh"]()
    _bump(feed)
    _game(feed, "dwproton-11.0-23")
    assert feed["refresh"]() == []
    assert _tag({"backend": KIND}) == NEWER
    _bump(feed)
    _game(feed, "dwproton-11.0-23", previous_tag=NEWER)
    assert feed["refresh"]()
    assert _tag({"backend": KIND}) == "dwproton-11.0-23"


def test_a_replayed_epoch_keeps_the_entry(feed):
    feed["doc"]["epoch"] = 5
    _game(feed, NEWER)
    feed["refresh"]()
    feed["tick"]()
    feed["doc"]["epoch"] = 4
    feed["doc"].pop("games")
    assert feed["refresh"]() == []
    assert _tag({"backend": KIND}) == NEWER


def test_a_later_file_without_the_entry_drops_it_and_says_so(feed):
    _game(feed, HELD, hold=True)
    feed["refresh"]()
    _bump(feed)
    feed["doc"].pop("games")
    change, = feed["refresh"]()
    assert (change.kind, change.previous_tag, change.tag) == (KIND, HELD, NEW)
    assert _tag({"backend": KIND}) == NEW


def test_a_game_change_names_its_game_and_only_when_the_build_moves(feed):
    _game(feed, NEWER)
    _game(feed, "dwproton-11.0-21", kind="direct-genshin")  # older than the family: no effect
    changes = feed["refresh"]()
    assert [(c.kind, c.tag) for c in changes] == [("", NEW), (KIND, NEWER)]


# ---- installing and using it ---------------------------------------------------------------


def test_install_takes_the_entry_build(feed, monkeypatch):
    _game(feed, NEWER)
    feed["refresh"]()
    seen = []

    def fetch(url, path, **kw):
        seen.append((url, kw["expected_sha256"], kw["expected_size"]))
        raise runners.download.DownloadError("stop")

    monkeypatch.setattr(runners.download, "download", fetch)
    monkeypatch.setattr(runners.diskspace, "check_space", lambda *a: None)
    with pytest.raises(runners.download.DownloadError):
        runners.ensure_pinned("dwproton", **gamerunner.pin_args({"backend": KIND}, "dwproton"))
    assert f"/{NEWER}/{NEWER}-x86_64.tar.xz" in seen[0][0]
    assert seen[0][2] == 7


def _backend(profile, data=None):
    from nadare.backends.winegame_parts.runner import RunnerMixin

    backend = RunnerMixin()
    backend.kind = profile["backend"]
    backend.ctx = types.SimpleNamespace(
        profile=profile, config=types.SimpleNamespace(data=data or {}), emit=lambda *_: None,
        cancel=None,
    )
    return backend


def test_play_uses_the_entry_and_other_games_the_recommendation(feed):
    _game(feed, NEWER)
    feed["refresh"]()
    pin, mine = make_runner(NEW), make_runner(NEWER)
    assert _backend({"backend": KIND}).resolve_runner() == (str(mine), "proton")
    assert _backend({"backend": KIND, "runner": "dwproton"}).resolve_runner()[0] == str(mine)
    assert _backend({"backend": "direct-genshin"}).resolve_runner() == (str(pin), "proton")
    assert _backend({"backend": KIND, "runner": str(pin)}).resolve_runner()[0] == str(pin)


def test_czn_uses_its_entry(feed):
    from nadare.backends.czn.backend_parts.runner import RunnerMixin

    _game(feed, HELD, kind="stove-czn", hold=True)
    feed["refresh"]()
    make_runner(NEW)
    held = make_runner(HELD)
    backend = RunnerMixin()
    backend.kind = "stove-czn"
    backend._runners_dir = runners.paths.runners_dir
    backend.ctx = types.SimpleNamespace(
        profile={"backend": "stove-czn"}, config=types.SimpleNamespace(data={}),
        emit=lambda *_: None, cancel=None,
    )
    assert backend.resolve_runner() == (str(held), "proton")


def test_launch_facts_call_the_entry_build_recommended(feed):
    _game(feed, NEWER)
    feed["refresh"]()
    pin, mine = make_runner(NEW), make_runner(NEWER)
    args = gamerunner.pin_args({"backend": KIND}, "dwproton")
    facts = runners.launch_facts(mine, **args)
    assert facts["runner_recommended"] and facts["runner_default"] == NEWER
    assert not runners.launch_facts(pin, **args)["runner_recommended"]
    assert runners.launch_facts(pin)["runner_recommended"]


# ---- keeping and fetching builds -----------------------------------------------------------


def test_cleanup_keeps_a_build_a_game_entry_needs(feed, tmp_path):
    _game(feed, HELD, hold=True, from_version="4.0")
    feed["refresh"]()
    pin, held = make_runner(NEW), make_runner(HELD)
    old = make_runner("dwproton-11.0-18")
    # The version limit is not met yet: the build is still kept, it will be needed.
    profiles = {"w": {"backend": KIND}, "g": {"backend": "direct-genshin"}}
    assert runners.runner_usage(profiles)[str(held)] == ["w"]
    assert runners.unused_old_runners(profiles) == [old]
    runnercleanup.after_download(pin, profiles)
    assert held.exists()
    assert held in runners.unused_old_runners({"g": profiles["g"]})


def test_only_players_of_the_game_fetch_its_build(feed):
    _game(feed, NEWER)
    feed["refresh"]()
    make_runner(NEW)
    assert gamerunner.prefetch_specs({"g": {"backend": "direct-genshin"}}) == []
    spec, = gamerunner.prefetch_specs({"w": {"backend": KIND}, "w2": {"backend": KIND}})
    assert spec.tested[0] == NEWER
    assert gamerunner.prefetch_specs({"w": {"backend": KIND, "runner": NEW}}) == []


def test_a_held_game_alone_does_not_fetch_the_recommendation(feed):
    _game(feed, OLD, hold=True)
    spec = runners.RUNNERS["dwproton"]
    feed["doc"]["games"][KIND]["dwproton"].update(
        sha256=spec.tested[1], size=spec.pinned_asset[1]
    )
    feed["refresh"]()
    make_runner(OLD)
    held = {"w": {"backend": KIND}}
    assert runners.prefetch_families(held) == [] and gamerunner.prefetch_specs(held) == []
    assert runners.prefetch_families({**held, "g": {"backend": "direct-genshin"}}) == ["dwproton"]


def test_prefetch_downloads_the_game_build(feed, monkeypatch):
    _game(feed, NEWER)
    make_runner(NEW)
    got = []
    monkeypatch.setattr(
        runners, "ensure_pinned", lambda family, **kw: got.append((family, kw["pin"].tested[0]))
    )
    runners.prefetch({"w": {"backend": KIND}})
    assert got == [("dwproton", NEWER)]


# ---- a runner the player chose -------------------------------------------------------------


def test_a_chosen_older_build_is_reported_but_never_changed(feed, tmp_path):
    _game(feed, NEWER, from_version="4.0")
    feed["refresh"]()
    chosen = make_runner(NEW)
    profile = {
        "backend": KIND, "runner": str(chosen), "install_dir": _installed(tmp_path, "4.0"),
    }
    before = copy.deepcopy(profile)
    assert gamerunner.needs_newer(profile) == (chosen.name, NEWER)
    assert runners.behind_pin(profile) == (chosen.name, NEWER)
    assert profile == before
    older_game = _installed(tmp_path, "3.9", "b")
    assert gamerunner.needs_newer({**profile, "install_dir": older_game}) is None
    assert gamerunner.needs_newer({**profile, "backend": "direct-genshin"}) is None
    assert gamerunner.needs_newer({**profile, "runner": NEWER}) is None
    assert gamerunner.needs_newer({**profile, "runner": "GE-Proton10-1"}) is None
    assert gamerunner.needs_newer({**profile, "runner": ""}) is None


@pytest.mark.parametrize("tag", [NEW, "dwproton-11.0-21"])
def test_a_chosen_older_build_is_reported_once_the_recommendation_caught_up(feed, tmp_path, tag):
    """WuWa 4.0 needs 11.0-20, the shared build by now: a game fixed to 11.0-19 still fails."""
    _game(feed, tag, from_version="4.0")
    feed["refresh"]()
    chosen = make_runner("dwproton-11.0-19")
    profile = {
        "backend": KIND, "runner": str(chosen), "install_dir": _installed(tmp_path, "4.0"),
    }
    assert gamerunner.pin_args(profile, "dwproton") == {}  # the default is new enough
    assert gamerunner.needs_newer(profile) == (chosen.name, tag)
    older_game = _installed(tmp_path, "3.9", "b")
    assert gamerunner.needs_newer({**profile, "install_dir": older_game}) is None
    assert gamerunner.needs_newer({**profile, "runner": NEW}) is None


def test_a_chosen_build_on_the_held_tag_is_not_behind(feed):
    _game(feed, "dwproton-11.0-21", hold=True)
    feed["refresh"]()
    assert runners.behind_pin({"backend": KIND, "runner": "dwproton-11.0-21"}) is None
    assert gamerunner.needs_newer({"backend": KIND, "runner": HELD}) is None
    assert runners.behind_pin({"backend": "direct-genshin", "runner": "dwproton-11.0-21"})


def test_switching_clears_the_chosen_build_wherever_it_is_stored(feed):
    profile = {
        "backend": KIND, "runner": OLD, "extra": {"proton_runner": OLD, "keep": 1},
        "wine_binary": f"/x/{OLD}/files/bin/wine",
    }
    gamerunner.follow_default(profile, "dwproton", {})
    assert runners.profile_runner_value(profile) == "" and "wine_binary" not in profile
    assert profile["extra"] == {"keep": 1}


def test_switching_keeps_the_family_when_the_default_is_another_one(feed, monkeypatch):
    monkeypatch.setattr(runners, "default_family", lambda kind, **_: "ge")
    profile = {"backend": KIND, "runner": OLD}
    gamerunner.follow_default(profile, "dwproton", {})
    assert profile["runner"] == "dwproton"


def test_a_critical_offer_follows_the_game_entry(feed):
    from nadare.core import runnerindex

    _game(feed, OLD, hold=True)
    spec = runners.RUNNERS["dwproton"]
    feed["doc"]["games"][KIND]["dwproton"].update(
        sha256=spec.tested[1], size=spec.pinned_asset[1]
    )
    change, = (c for c in feed["refresh"]() if not c.kind)
    profiles = {
        "held": {"backend": KIND, "runner": OLD},
        "other": {"backend": "direct-genshin", "runner": OLD},
    }
    assert runnerindex.critical_offers(change, profiles) == ["other"]


# ---- the same answer everywhere ------------------------------------------------------------


def test_the_report_names_the_entry_build(feed):
    from nadare.core import report

    _game(feed, NEWER)
    feed["refresh"]()
    assert NEWER in report._runner_label({"backend": KIND})
    assert NEW in report._runner_label({"backend": "direct-genshin"})


def test_the_next_check_is_due_after_the_refresh_limit(feed):
    from nadare.core import runnerindex

    assert runnerindex.due()
    feed["refresh"]()
    assert not runnerindex.due()
    feed["tick"]()
    assert runnerindex.due()


# ---- the maintainer script -----------------------------------------------------------------


def _write(tmp_path, tag, *args, previous=None):
    archive = tmp_path / (tag + "-x86_64.tar.xz")
    archive.write_bytes(b"archive")
    output = tmp_path / "out.json"
    start = ["--epoch", "1"]
    if previous is not None:
        saved = tmp_path / "previous.json"
        saved.write_text(json.dumps(previous))
        start = ["--previous", str(saved)]
    result = _run_script(
        tag, str(archive), *start, "--test-report", "https://example.org/t", *args,
        "--output", str(output),
    )
    return result, json.loads(output.read_text()) if output.exists() else None


def test_the_script_writes_an_entry_the_app_accepts(feed, tmp_path):
    result, doc = _write(
        tmp_path, NEWER, "--game", KIND, "--from-version", "4.0", previous=feed["doc"]
    )
    assert result.returncode == 0, result.stderr
    assert doc["epoch"] == 2 and doc["runners"] == feed["doc"]["runners"]
    assert doc["games"][KIND]["dwproton"]["from_version"] == "4.0"
    feed["doc"] = doc
    feed["refresh"]()
    assert _tag({"backend": KIND, "install_dir": _installed(tmp_path, "4.0")}) == NEWER


def test_the_script_keeps_entries_when_a_family_moves(feed, tmp_path):
    _game(feed, HELD, hold=True)
    result, doc = _write(tmp_path, NEWER, previous=feed["doc"])
    assert result.returncode == 0, result.stderr
    assert doc["games"] == feed["doc"]["games"]


def test_the_script_writes_a_hold_and_can_drop_it(feed, tmp_path):
    result, doc = _write(tmp_path, HELD, "--game", KIND, "--hold", previous=feed["doc"])
    assert result.returncode == 0, result.stderr
    assert doc["games"][KIND]["dwproton"]["hold"] is True
    saved = tmp_path / "held.json"
    saved.write_text(json.dumps(doc))
    output = tmp_path / "dropped.json"
    result = _run_script(
        "--drop-game", KIND, "--previous", str(saved), "--output", str(output)
    )
    assert result.returncode == 0, result.stderr
    dropped = json.loads(output.read_text())
    assert "games" not in dropped and dropped["epoch"] == doc["epoch"] + 1


@pytest.mark.parametrize(
    "args",
    [
        ("--game", "direct-nothing"),
        ("--hold",),
        ("--from-version", "4.0"),
        ("--game", KIND, "--from-version", "soon"),
    ],
)
def test_the_script_refuses_an_entry_the_app_would_not_use(feed, tmp_path, args):
    result, doc = _write(tmp_path, NEWER, *args, previous=feed["doc"])
    assert result.returncode == 2 and doc is None


def test_the_script_needs_a_family_part_for_a_game_entry(tmp_path):
    """The app refuses a file with no families, so a first file cannot hold only a game."""
    result, doc = _write(tmp_path, NEWER, "--game", KIND)
    assert result.returncode == 2 and doc is None


# ---- a game that needs one family ----------------------------------------------------------


def test_a_game_on_another_family_is_told_which_one_it_needs(feed, tmp_path):
    _game(feed, NEWER, from_version="4.0", needs_family=True)
    feed["refresh"]()
    game = {"backend": KIND, "install_dir": _installed(tmp_path, "4.0")}
    chosen = {**game, "runner": "GE-Proton10-1"}
    before = copy.deepcopy(chosen)
    assert gamerunner.needs_family(chosen) == ("GE-Proton10-1", "dwproton", NEWER)
    assert NEWER in gamerunner.needs_newer_note(chosen)
    assert chosen == before
    # A family id follows that family's pin; it is the wrong family all the same.
    assert gamerunner.needs_family({**game, "runner": "ge"})[1:] == ("dwproton", NEWER)
    assert gamerunner.needs_family(game) is None
    assert gamerunner.needs_family({**game, "runner": OLD}) is None
    assert gamerunner.needs_family({**game, "runner": "/opt/my-own-build"}) is None
    assert gamerunner.needs_family({**chosen, "backend": "direct-genshin"}) is None
    older_game = _installed(tmp_path, "3.9", "b")
    assert gamerunner.needs_family({**chosen, "install_dir": older_game}) is None


def test_a_plain_entry_says_nothing_about_other_families(feed):
    _game(feed, NEWER)
    feed["refresh"]()
    assert gamerunner.needs_family({"backend": KIND, "runner": "GE-Proton10-1"}) is None


def test_a_family_with_its_own_entry_is_good_enough(feed):
    _game(feed, NEWER, needs_family=True)
    _game(feed, "GE-Proton11-15", family="ge")
    feed["refresh"]()
    assert gamerunner.needs_family({"backend": KIND, "runner": "GE-Proton10-1"}) is None


def test_the_family_steam_deck_mode_picks_counts_too(feed, monkeypatch):
    monkeypatch.setattr(runners, "default_family", lambda kind, **_: "ge")
    _game(feed, NEWER, needs_family=True)
    feed["refresh"]()
    profile = {"backend": KIND}
    assert gamerunner.needs_family(profile, {})[1:] == ("dwproton", NEWER)
    gamerunner.follow_default(profile, "dwproton", {})
    assert profile["runner"] == "dwproton" and gamerunner.needs_family(profile, {}) is None


def test_a_bad_family_flag_rejects_the_file(feed):
    _game(feed, NEWER, needs_family="yes")
    assert feed["refresh"]() == []
    assert runners.pinned_tag("dwproton") == OLD


def test_the_script_writes_the_family_flag_for_a_game_only(feed, tmp_path):
    result, doc = _write(tmp_path, NEWER, "--needs-family", previous=feed["doc"])
    assert result.returncode == 2 and doc is None
    result, doc = _write(tmp_path, NEWER, "--game", KIND, "--needs-family", previous=feed["doc"])
    assert result.returncode == 0, result.stderr
    assert doc["games"][KIND]["dwproton"]["needs_family"] is True


# ---- the check before a game starts --------------------------------------------------------


@pytest.fixture
def cli(monkeypatch):
    """``nadare launch`` up to the game, which records the recommended build it would use."""
    from nadare import app, launchnotice
    from nadare.core import launchgate

    monkeypatch.setattr(launchnotice, "check_direct_update", lambda *_a: None)
    used = []
    monkeypatch.setattr(
        launchgate, "play", lambda *_a, **_k: used.append(runners.pinned_tag("dwproton")) or 0
    )

    def launch(**settings):
        config = types.SimpleNamespace(data=settings, profiles={})
        assert app._launch_backend(types.SimpleNamespace(), "wuwa", config=config) == 0
        return used[-1]

    return launch


def test_a_shortcut_launch_gets_a_due_bump_first(feed, cli):
    assert cli() == NEW
    calls = len(feed["calls"])
    assert cli() == NEW and len(feed["calls"]) == calls  # fresh: no second request


def test_a_shortcut_launch_offline_starts_on_the_saved_pin(feed, cli):
    feed["error"] = OSError("offline")
    assert cli() == OLD


def test_a_shortcut_launch_checks_nothing_with_update_checks_off(feed, cli):
    assert cli(check_updates=False) == OLD
    assert feed["calls"] == []


def test_a_slow_check_does_not_hold_a_shortcut_launch(feed, cli, monkeypatch):
    import threading

    from nadare.core import indexfetch, runnerindex

    release, ended = threading.Event(), threading.Event()

    def slow(*_a, **_k):
        release.wait(10)
        ended.set()
        raise OSError("too late")

    monkeypatch.setattr(indexfetch, "open_bytes", slow)
    monkeypatch.setattr(runnerindex, "PLAY_WAIT", 0.05)
    try:
        assert cli() == OLD
        assert not ended.is_set()
    finally:
        release.set()
        ended.wait(5)
