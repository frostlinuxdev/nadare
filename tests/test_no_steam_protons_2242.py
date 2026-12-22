# SPDX-License-Identifier: GPL-3.0-or-later
"""Steam's Proton builds are not listed or used by Nadare (#2242, supersedes part of #2165).

Valve's Proton cannot start in the Sandbox until Steam has run it once (its first-run fixups
write into its own read-only folder, #2240), carries none of the game fixes, and is not checked
by Nadare. The Runner list and the offline fallback offer Nadare's own builds only. A profile
saved on Valve's Proton (``steamapps/common/Proton*``) runs on Default instead and says so; a
folder the player names elsewhere (a compatibilitytools.d build) is still honoured.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context
from runner_layout import make_runner

from nadare.core import runners
from nadare.core.backends import get
from nadare.gui.settings_parts import extras

PIN = "dwproton-11.0-20"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    own = tmp_path / "runners"
    own.mkdir()
    tools = tmp_path / "steam" / "compatibilitytools.d"
    tools.mkdir(parents=True)
    common = tmp_path / "steam" / "steamapps" / "common"
    common.mkdir(parents=True)
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: own)
    monkeypatch.setattr(runners, "STEAM_TOOL_DIRS", (str(tools),))
    monkeypatch.setattr(runners, "STEAM_COMMON_DIRS", (str(common),))
    monkeypatch.setattr(runners, "SYSTEM_PROTON_DIRS", ())
    return own, tools, common


def _valve(common, name="Proton 11.0"):
    return make_runner(common / name, version=f"1789520217 proton-{name}")


# ---- the Runner list ----------------------------------------------------------------------
def test_the_runner_list_has_no_steam_builds(dirs):
    own, tools, common = dirs
    valve = _valve(common)
    ge = make_runner(tools / "GE-Proton10-25")
    mine = make_runner(own / f"{PIN}-x86_64")
    values = [value for _label, value in extras.discover_runners("direct-genshin")]
    assert values[0] == ""  # Default · recommended
    assert str(mine) in values
    assert str(valve) not in values and str(ge) not in values


def test_all_runners_is_nadares_own(dirs):
    own, _tools, common = dirs
    _valve(common)
    mine = make_runner(own / f"{PIN}-x86_64")
    assert runners.all_runners() == [mine]


def test_latest_never_picks_a_steam_build(dirs):
    own, _tools, common = dirs
    _valve(common, "Proton 99.0")
    mine = make_runner(own / f"{PIN}-x86_64")
    assert runners.resolve_runner("latest") == mine


def test_steam_builds_still_show_their_source(dirs):
    own, tools, common = dirs
    valve = _valve(common)
    ge = make_runner(tools / "GE-Proton10-25")
    mine = make_runner(own / f"{PIN}-x86_64")
    rows = {row["path"]: row["source"] for row in runners.list_runners()}
    assert rows[str(mine)] == "nadare"
    assert rows[str(valve)] == "steam" and rows[str(ge)] == "steam"


# ---- the offline fallback -----------------------------------------------------------------
def test_the_fallback_never_uses_a_steam_build(dirs):
    _own, tools, _common = dirs
    make_runner(tools / f"{PIN}-x86_64")
    assert runners.fallback_build("dwproton") is None


def test_the_fallback_still_uses_an_own_older_build(dirs):
    own, _tools, _common = dirs
    older = make_runner(own / "dwproton-11.0-13-x86_64")
    assert runners.fallback_build("dwproton") == older


def test_the_fallback_passes_over_a_damaged_build(dirs):
    own, _tools, _common = dirs
    older = make_runner(own / "dwproton-11.0-13-x86_64")
    damaged = make_runner(own / "dwproton-11.0-21-x86_64")
    (damaged / "files/lib/wine/x86_64-windows/ntdll.dll").unlink()
    assert runners.fallback_build("dwproton") == older


# ---- a profile saved on Valve's Proton ---------------------------------------------------
def test_valves_proton_in_a_profile_reads_as_default(dirs):
    _own, _tools, common = dirs
    valve = _valve(common)
    profile = {"backend": "direct-genshin", "runner": str(valve)}
    assert runners.profile_runner_value(profile) == ""
    assert runners.dropped_steam_runner(profile) == valve.name


def test_a_named_compatibilitytools_build_is_still_honoured(dirs):
    _own, tools, _common = dirs
    ge = make_runner(tools / "GE-Proton10-25")
    profile = {"backend": "direct-genshin", "runner": str(ge)}
    assert runners.profile_runner_value(profile) == str(ge)
    assert runners.dropped_steam_runner(profile) is None


def test_own_and_unset_runners_are_not_dropped(dirs):
    own, _tools, _common = dirs
    mine = make_runner(own / f"{PIN}-x86_64")
    assert runners.dropped_steam_runner({"runner": str(mine)}) is None
    assert runners.dropped_steam_runner({}) is None
    assert runners.dropped_steam_runner({"runner": "dwproton"}) is None


def test_a_game_saved_on_valves_proton_launches_on_default_and_says_so(dirs, tmp_path):
    own, _tools, common = dirs
    valve = _valve(common)
    mine = make_runner(own / f"{PIN}-x86_64")
    profile = {"prefix": str(tmp_path / "prefix"), "runner": str(valve)}
    backend = get("direct-genshin")(make_context(tmp_path, "direct-genshin", profile))
    assert backend._wanted_family() == "dwproton"
    proton, kind = backend.resolve_runner()
    assert (proton, kind) == (str(mine), "proton")
    note = backend._runtime_note()
    assert valve.name in note and "Default" in note


# ---- doctor -------------------------------------------------------------------------------
def test_doctor_names_steam_builds_as_not_used(dirs):
    from nadare import doctor

    _own, tools, common = dirs
    _valve(common)
    make_runner(tools / "GE-Proton10-25")
    line = doctor._steam_runners_line()
    assert line is not None
    assert "not used by Nadare" in line
    assert "Proton 11.0" in line and "GE-Proton10-25" in line


def test_doctor_says_nothing_without_steam_builds(dirs):
    from nadare import doctor

    assert doctor._steam_runners_line() is None


def test_a_wine_game_saved_on_valves_proton_runs_on_default_too(dirs, tmp_path):
    """The hand-added Wine backend reads the runner the same way (#2260)."""
    _own, _tools, common = dirs
    valve = _valve(common)
    profile = {"prefix": str(tmp_path / "prefix"), "runner": str(valve), "exe": "x.exe"}
    backend = get("wine")(make_context(tmp_path, "wine", profile))
    assert backend._runner() == runners.DEFAULT_FAMILY


def test_settings_shows_default_and_drops_valves_proton_on_save_for_wine(dirs, tmp_path):
    """Settings uses profile_runner_value so Valve's Proton shows as Default (#2269)."""
    from PyQt6.QtWidgets import QApplication

    from nadare.core.config import Config
    from nadare.gui.settings import SettingsPage

    QApplication.instance() or QApplication([])
    _own, _tools, common = dirs
    valve = _valve(common)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("game", backend="wine", runner=str(valve))
    page = SettingsPage()
    try:
        page.load(config, "game")
        assert page.runner.currentData() == ""
        assert valve.name not in page.runner.currentText()
        page.save()
        saved = config.profile("game")
        assert not saved.get("runner")
    finally:
        page.deleteLater()


def test_settings_keeps_compatibilitytools_runner_for_wine(dirs, tmp_path):
    """A custom compatibilitytools.d runner on a wine profile stays shown and saved (#2269)."""
    from PyQt6.QtWidgets import QApplication

    from nadare.core.config import Config
    from nadare.gui.settings import SettingsPage

    QApplication.instance() or QApplication([])
    _own, tools, _common = dirs
    ge = make_runner(tools / "GE-Proton10-25")
    config = Config.load(tmp_path / "config.json")
    config.add_profile("game", backend="wine", runner=str(ge))
    page = SettingsPage()
    try:
        page.load(config, "game")
        assert page.runner.currentData() == str(ge)
        page.save()
        saved = config.profile("game")
        assert saved.get("runner") == str(ge)
    finally:
        page.deleteLater()
