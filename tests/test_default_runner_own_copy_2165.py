# SPDX-License-Identifier: GPL-3.0-or-later
"""The Default runner is only Nadare's own pinned copy; Steam's Protons only when picked (#2165).

A Steam copy of the pinned tag is never checked by Nadare (no manifest, no sha256), so it must
not stand in for the pin: a missing or damaged own copy is downloaded again. Since #2242 Steam's
builds are neither listed nor the offline stand-in; a folder the player names still runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _czn_test_helpers import _make_backend, make_backend_context  # noqa: F401
from runner_layout import make_runner

from nadare.core import runners
from nadare.core.backends import BackendError
from nadare.gui.settings_parts import extras

PIN = "dwproton-11.0-17"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    own = tmp_path / "runners"
    own.mkdir()
    steam = tmp_path / "steam" / "compatibilitytools.d"
    steam.mkdir(parents=True)
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: own)
    monkeypatch.setattr(runners, "STEAM_TOOL_DIRS", (str(steam),))
    monkeypatch.setattr(runners, "STEAM_COMMON_DIRS", ())
    monkeypatch.setattr(runners, "SYSTEM_PROTON_DIRS", ())
    return own, steam


def _steam_pin(steam: Path) -> Path:
    return make_runner(steam / f"{PIN}-x86_64", version=f"1789520217 {PIN}")


def _fake_install(own: Path, calls: list):
    def install(family, *, latest=False, emit=None, cancel=None, force=False):
        calls.append((family, force))
        return make_runner(own / f"{PIN}-x86_64")

    return install


# ---- the default resolves only to Nadare's copy -------------------------------------------
def test_a_steam_copy_of_the_pin_is_not_the_installed_pin(dirs):
    _own, steam = dirs
    _steam_pin(steam)
    assert runners.installed_pinned("dwproton") is None


def test_a_steam_copy_of_the_pin_is_downloaded_over_not_reused(dirs, monkeypatch):
    own, steam = dirs
    _steam_pin(steam)
    calls: list = []
    monkeypatch.setattr(runners, "install", _fake_install(own, calls))
    found = runners.ensure_pinned("dwproton")
    assert calls and found.parent == own


def test_a_damaged_own_copy_with_a_steam_copy_present_is_downloaded(dirs, monkeypatch):
    own, steam = dirs
    _steam_pin(steam)
    damaged = make_runner(own / f"{PIN}-x86_64")
    (damaged / "files" / "bin" / "wine").unlink()
    calls: list = []
    monkeypatch.setattr(runners, "install", _fake_install(own, calls))
    found = runners.ensure_pinned("dwproton")
    assert calls and found.parent == own


def test_a_family_id_does_not_resolve_to_a_steam_copy(dirs):
    _own, steam = dirs
    _steam_pin(steam)
    with pytest.raises(runners.RunnerError):
        runners.resolve_runner("dwproton")


def test_a_profile_naming_the_steam_folder_gets_that_folder_and_it_is_logged_as_steam(dirs):
    _own, steam = dirs
    copy = _steam_pin(steam)
    assert runners.resolve_runner(str(copy)) == copy
    assert runners.runner_source(copy) == "steam"
    line = runners.describe_runner(copy)
    assert str(copy) in line and "steam" in line


def test_the_source_of_own_and_custom_runners(dirs, tmp_path):
    own, _steam = dirs
    mine = make_runner(own / f"{PIN}-x86_64")
    custom = make_runner(tmp_path / "elsewhere" / "my-proton")
    assert runners.runner_source(mine) == "nadare"
    assert runners.runner_source(custom) == "custom"
    assert "nadare" in runners.describe_runner(mine)
    assert str(custom) in runners.describe_runner(custom)


# ---- in-use checks and cleanup ------------------------------------------------------------
def test_installed_family_counts_only_nadares_builds(dirs):
    own, steam = dirs
    make_runner(steam / "dwproton-11.0-99-x86_64")
    assert runners.installed_family("dwproton") is None
    older = make_runner(own / "dwproton-11.0-13-x86_64")
    assert runners.installed_family("dwproton") == older


def test_an_own_fallback_build_stays_in_use_next_to_a_newer_steam_build(dirs):
    own, steam = dirs
    make_runner(steam / "dwproton-11.0-99-x86_64")
    older = make_runner(own / "dwproton-11.0-13-x86_64")
    usage = runners.runner_usage({"g": {"backend": "stove-czn", "runner": "dwproton"}})
    assert usage[str(older)] == ["g"]
    assert older not in runners.unused_old_runners(
        {"g": {"backend": "stove-czn", "runner": "dwproton"}}
    )


def test_a_steam_pin_does_not_hide_the_prefetch(dirs):
    own, steam = dirs
    _steam_pin(steam)
    make_runner(own / "dwproton-11.0-13-x86_64")
    profiles = {"g": {"backend": "stove-czn", "runner": "dwproton"}}
    assert runners.prefetch_families(profiles) == ["dwproton"]


def test_launch_facts_do_not_call_a_steam_copy_the_recommended_build(dirs):
    _own, steam = dirs
    copy = _steam_pin(steam)
    assert runners.launch_facts(copy)["runner_recommended"] is False


# ---- the Settings list --------------------------------------------------------------------
def test_the_settings_list_leaves_steam_entries_out(dirs):
    """Steam's builds are not offered at all any more (#2242)."""
    own, steam = dirs
    copy = _steam_pin(steam)
    mine = make_runner(own / "dwproton-11.0-13-x86_64")
    labels = {value: label for label, value in extras.discover_runners("stove-czn")}
    assert str(copy) not in labels
    assert "Steam" not in labels[str(mine)]


def test_list_runners_names_the_source(dirs):
    own, steam = dirs
    copy = _steam_pin(steam)
    mine = make_runner(own / "dwproton-11.0-13-x86_64")
    rows = {row["path"]: row["source"] for row in runners.list_runners()}
    assert rows[str(copy)] == "steam" and rows[str(mine)] == "nadare"


# ---- CZN: offline fallback ----------------------------------------------------------------
def test_offline_czn_does_not_fall_back_to_a_steam_copy(
    dirs,
    make_backend_context,  # noqa: F811
    tmp_path,
):
    """Steam's builds are never the offline stand-in any more (#2242)."""
    _own, steam = dirs
    _steam_pin(steam)
    backend = _make_backend(make_backend_context, tmp_path / "prefix")
    with pytest.raises(BackendError):
        backend._pinned_runner("dwproton")


def test_czn_with_a_steam_pin_and_no_own_copy_tries_the_download_first(
    dirs,
    make_backend_context,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    own, steam = dirs
    _steam_pin(steam)
    backend = _make_backend(make_backend_context, tmp_path / "prefix")
    tried = []

    def download(rid, latest):
        tried.append(rid)
        return make_runner(own / f"{PIN}-x86_64")

    monkeypatch.setattr(backend, "_download_runner", download)
    assert backend._pinned_runner("dwproton").parent == own
    assert tried == ["dwproton"]


# ---- launch log lines name the folder and the source -------------------------------------
def test_the_runner_log_line_names_the_folder_and_source(dirs):
    own, steam = dirs
    copy = _steam_pin(steam)
    mine = make_runner(own / f"{PIN}-x86_64", version=f"1789520217 {PIN}")
    assert runners.runner_log_line(copy) == f"runner: {PIN} from {copy} (steam)"
    assert runners.runner_log_line(mine) == f"runner: {PIN} from {mine} (nadare)"


def test_the_plain_wine_log_line_is_unchanged():
    assert runners.runner_log_line(None) == "runner: system Wine"


def test_the_wine_backend_runner_line_names_the_folder(dirs, tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends.wine import WineBackend

    _own, steam = dirs
    copy = _steam_pin(steam)
    backend = WineBackend(make_context(tmp_path, "wine", {"runner": str(copy)}))
    line = backend._runner_line(str(copy))
    assert line.startswith("runner: Proton") and f"{copy} (steam)" in line


def test_the_winegame_runtime_note_names_the_folder(dirs, tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends.winegame import WineGameBackend

    own, _steam = dirs
    mine = make_runner(own / f"{PIN}-x86_64")
    backend = WineGameBackend(make_context(tmp_path, "wine", {}))
    monkeypatch.setattr(backend, "resolve_runner", lambda: (str(mine), "proton"))
    assert f"from {mine} (nadare)" in backend._runtime_note()


def test_the_czn_runner_line_names_the_folder(
    dirs,
    make_backend_context,  # noqa: F811
    tmp_path,
):
    _own, steam = dirs
    copy = _steam_pin(steam)
    backend = _make_backend(make_backend_context, tmp_path / "prefix")
    assert backend._runner_note(copy) == f"runner: {PIN} from {copy} (steam)"
