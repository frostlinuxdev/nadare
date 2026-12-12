# SPDX-License-Identifier: GPL-3.0-or-later
"""#1940: a per-game "Graphics API" setting that adds the game's own launch flag.

Automatic (the default) leaves every command line exactly as it was. The other choices are
the APIs each game accepts, mapped to that game's switch; a game outside the table shows no
setting. A value the table no longer offers counts as Automatic. A switch the player wrote in
Launch arguments wins over the setting.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import graphics_api
from nadare.core import graphicsapi
from nadare.core.backends import get, kinds

EXE = Path("/games/x/Game.exe")
#: kind -> {choice: the flags it adds}
EXPECTED = {
    "direct-wuwa": {"dx11": ["-dx11"], "dx12": ["-dx12"]},
    "direct-endfield": {"vulkan": ["-force-vulkan"], "dx11": ["-force-d3d11"]},
    "direct-zzz": {"dx11": ["-use-d3d11"], "dx12": ["-use-d3d12"]},
    # Unreal 5: the launcher stub adds no switch, so Automatic is the game's own default.
    "direct-silverpalace": {"dx11": ["-dx11"], "dx12": ["-dx12"]},
    "direct-pgr": {"dx11": ["-force-d3d11"], "dx12": ["-force-d3d12"]},
    "stellasora-yostar": {"dx11": ["-force-d3d11"]},
}
#: Kinds whose command line is a wrapper (a handoff helper, not the game): their switch is
#: appended after the wrapper's own arguments, and their launcher route takes no game switch.
#: tests/test_silverpalace_launch_handoff.py covers both.
WRAPPED = frozenset({"direct-silverpalace"})
#: The kinds these argv tests run; the rest of the table is covered by the assertions below.
PLAIN = sorted(set(EXPECTED) - WRAPPED)
ALL_FLAGS = {
    "-dx11",
    "-dx12",
    "-force-vulkan",
    "-force-d3d11",
    "-force-d3d12",
    "-use-d3d11",
    "-use-d3d12",
}


@pytest.fixture(autouse=True)
def _fake_silverpalace_launcher(monkeypatch):
    """Silver Palace's launcher route unpacks the launcher on Play; keep these tests offline."""
    from nadare.core import silverpalace_launcher as spl

    def ensure(prefix, **_kwargs):
        folder = spl.launcher_dir(prefix) / "1.2.8.2345"
        folder.mkdir(parents=True, exist_ok=True)
        (spl.launcher_dir(prefix) / spl.LAUNCHER_EXE).write_bytes(b"stub")
        (folder / spl.LAUNCHER_APP).write_bytes(b"app")
        return spl.launcher_path(prefix)

    monkeypatch.setattr(spl, "ensure_launcher", ensure)


@pytest.fixture(autouse=True)
def _no_endfield_helper(monkeypatch):
    """Endfield's launch helper (fetched online) passes the game's arguments through as they
    are; the Steam build path skips it, so these tests stay offline."""
    from nadare.core import endfield_shim

    monkeypatch.setattr(endfield_shim, "is_steam_build", lambda folder: True)


def _argv(tmp_path, kind, **profile) -> list[str]:
    values = {"install_dir": str(tmp_path / "game"), "prefix": str(tmp_path / "prefix")}
    values.update(profile)
    backend = get(kind)(make_context(tmp_path, kind, values))
    return backend._direct_argv(EXE)


def test_the_table_lists_exactly_the_games_and_their_choices():
    assert set(graphicsapi.TABLE) == set(EXPECTED)
    for kind, choices in EXPECTED.items():
        for value, flags in choices.items():
            assert list(graphicsapi.flags(kind, value)) == flags


@pytest.mark.parametrize("kind", PLAIN)
@pytest.mark.parametrize("saved", ["auto", "", None, "dx9", "metal", 3])
def test_automatic_and_stale_values_keep_todays_command_line(tmp_path, kind, saved):
    today = _argv(tmp_path, kind)
    profile = {} if saved is None else {"graphics_api": saved}
    assert _argv(tmp_path, kind, **profile) == today


@pytest.mark.parametrize("kind", PLAIN)
def test_automatic_adds_no_api_switch_except_wuwas_dx12(tmp_path, kind):
    flags = [arg for arg in _argv(tmp_path, kind) if arg in ALL_FLAGS]
    assert flags == (["-dx12"] if kind == "direct-wuwa" else [])


@pytest.mark.parametrize(
    "kind,value",
    [(k, v) for k, choices in sorted(EXPECTED.items()) if k not in WRAPPED for v in choices],
)
def test_each_choice_adds_its_switch_once(tmp_path, kind, value):
    argv = _argv(tmp_path, kind, graphics_api=value)
    assert [arg for arg in argv if arg in ALL_FLAGS] == EXPECTED[kind][value]
    assert argv[0] == str(EXE)


def test_wuwa_dx11_replaces_dx12_and_keeps_the_quality_switch(tmp_path):
    argv = _argv(tmp_path, "direct-wuwa", graphics_api="dx11")
    assert "-dx12" not in argv and "-dx11" in argv
    assert any(arg.startswith("-krqlv=") for arg in argv)


def test_the_choice_applies_with_the_players_own_launch_arguments(tmp_path):
    argv = _argv(tmp_path, "direct-zzz", graphics_api="dx11", launch_args="-popupwindow")
    assert "-use-d3d11" in argv and "-popupwindow" in argv


def test_a_switch_the_player_wrote_wins(tmp_path):
    argv = _argv(tmp_path, "direct-endfield", graphics_api="vulkan", launch_args="-force-d3d11")
    assert [arg for arg in argv if arg in ALL_FLAGS] == ["-force-d3d11"]


def test_only_the_games_in_the_table_offer_the_setting():
    for kind in kinds():
        keys = {option.key for option in get(kind).options}
        assert ("graphics_api" in keys) == (kind in EXPECTED), kind


@pytest.mark.parametrize("kind", sorted(EXPECTED))
def test_the_setting_is_a_choice_defaulting_to_automatic(kind):
    option = {o.key: o for o in get(kind).options}["graphics_api"]
    assert option.kind == "choice" and option.default == "auto"
    values = [value for _label, value in option.choices]
    assert values == ["auto", *EXPECTED[kind]]


def test_vulkan_says_the_renderer_setting_does_not_apply():
    option = {o.key: o for o in get("direct-endfield").options}["graphics_api"]
    assert "Renderer" in option.help and "Vulkan" in option.help


def test_the_mixin_is_on_every_game_in_the_table():
    for kind in EXPECTED:
        assert issubclass(get(kind), graphics_api.GraphicsApiMixin), kind


# ---- Settings ------------------------------------------------------------------------------
def test_settings_shows_and_saves_the_choice(tmp_path):
    from PyQt6.QtWidgets import QApplication

    from nadare.core.config import Config
    from nadare.gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.add_profile("sample", backend="direct-zzz")
    page = SettingsPage()
    try:
        page.load(config, "sample")
        combo = page.option_widget("graphics_api")
        assert combo.currentData() == "auto"
        combo.setCurrentIndex(combo.findData("dx11"))
        page.save()
        assert config.profile("sample")["graphics_api"] == "dx11"
    finally:
        page.deleteLater()
        app.processEvents()
