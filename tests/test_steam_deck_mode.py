# SPDX-License-Identifier: GPL-3.0-or-later
"""Steam Deck mode (#2046 follow-up).

On a Steam Deck, Azur Promilia (JP), when its profile names no runner and no display, runs on the
pinned GE-Proton under native Wayland: DW-Proton turns Steam Input off on Wayland, and Unity on X11
saves 800x800 on the rotated panel. Only Azur was tested on the Deck, so only Azur gets it;
every other game keeps its own defaults there. The setting exists only on a Deck (DMI: Valve
Jupiter or Galileo) and starts on there; elsewhere nothing changes and Settings does not show it.
"""

from __future__ import annotations

import os

import pytest

from nadare.core import graphics, runners, steamdeck


def _dmi(tmp_path, vendor: str, product: str):
    d = tmp_path / "dmi"
    d.mkdir(exist_ok=True)
    (d / "board_vendor").write_text(vendor + "\n")
    (d / "product_name").write_text(product + "\n")
    return d


# ---- detection -------------------------------------------------------------------------
@pytest.mark.parametrize("product", ["Jupiter", "Galileo"])
def test_a_deck_is_detected_from_dmi(tmp_path, product):
    assert steamdeck.detected(_dmi(tmp_path, "Valve", product), environ={})


@pytest.mark.parametrize(
    ("vendor", "product"),
    [("Valve", "Index"), ("ASUSTeK COMPUTER INC.", "ROG Ally RC71L"), ("LENOVO", "Jupiter")],
)
def test_other_hardware_is_not_a_deck(tmp_path, vendor, product):
    assert not steamdeck.detected(_dmi(tmp_path, vendor, product), environ={})


def test_unreadable_dmi_falls_back_to_the_steamdeck_variable(tmp_path):
    missing = tmp_path / "nope"
    assert not steamdeck.detected(missing, environ={})
    assert steamdeck.detected(missing, environ={"SteamDeck": "1"})
    assert not steamdeck.detected(missing, environ={"SteamDeck": "0"})


def test_dmi_wins_over_a_stray_variable(tmp_path):
    # A desktop PC with SteamDeck=1 exported (a Steam game-mode test) is still not a Deck.
    assert not steamdeck.detected(
        _dmi(tmp_path, "Micro-Star", "MS-7E12"), environ={"SteamDeck": "1"}
    )


# ---- the setting -----------------------------------------------------------------------
def test_on_by_default_on_a_deck():
    assert steamdeck.mode_on({}, is_deck=True)


def test_the_player_can_turn_it_off():
    assert not steamdeck.mode_on({"steam_deck_mode": False}, is_deck=True)


def test_never_on_elsewhere_even_if_stored():
    # A config copied from a Deck must not change a desktop PC.
    assert not steamdeck.mode_on({"steam_deck_mode": True}, is_deck=False)
    assert not steamdeck.mode_on({}, is_deck=False)


def test_a_damaged_value_reads_as_the_default():
    assert steamdeck.mode_on({"steam_deck_mode": "maybe"}, is_deck=True)


def test_the_config_knows_the_key_and_keeps_it_optional():
    from nadare.core import config

    assert "steam_deck_mode" in config.KNOWN_TOP_KEYS
    assert "steam_deck_mode" in config.OPTIONAL_TOP_KEYS


# ---- runner family ---------------------------------------------------------------------
@pytest.fixture
def modern_vulkan(monkeypatch):
    monkeypatch.setattr(graphics, "dxvk_ok", lambda: True)


AZUR = "azurpromilia-jp-yostar"


def test_deck_mode_prefers_ge_for_azur(modern_vulkan):
    assert runners.default_family(AZUR, deck_mode=True) == "ge"


@pytest.mark.parametrize(
    "kind",
    ["wine", "stove-czn", "launcher-nikke", "direct-nte", "direct-dna", "stellasora-yostar",
     "hbr-yostar", "direct-wuwa"],
)
def test_deck_mode_leaves_every_other_game_alone(modern_vulkan, kind):
    assert runners.default_family(kind, deck_mode=True) == runners.default_family(kind)
    assert not steamdeck.applies({}, kind, is_deck=True)


def test_only_azur_is_in_deck_mode():
    assert steamdeck.KINDS == frozenset({AZUR})


def test_without_deck_mode_the_default_stays(modern_vulkan):
    assert runners.default_family("wine") == "dwproton"
    assert runners.default_family("direct-gfl2-haoplay") == "ge"


def test_below_vulkan_13_deck_mode_stays_on_dw_proton(monkeypatch):
    monkeypatch.setattr(graphics, "dxvk_ok", lambda: False)
    assert runners.default_family(AZUR, deck_mode=True) == "dwproton"


# ---- the backend -----------------------------------------------------------------------
class _Config:
    def __init__(self, data):
        self.data = data


def _probe(profile=None, data=None, kind=AZUR):
    from nadare.backends.winegame_parts.runner import RunnerMixin

    class Probe(RunnerMixin):
        pass

    probe = Probe()
    probe.kind = kind
    probe.ctx = type("Ctx", (), {"profile": profile or {}, "config": _Config(data or {})})()
    return probe


@pytest.fixture
def on_a_deck(monkeypatch, modern_vulkan):
    monkeypatch.setattr(steamdeck, "detected", lambda *a, **k: True)


def test_the_backend_takes_ge_on_a_deck(on_a_deck):
    assert _probe()._wanted_family() == "ge"


def test_the_backend_keeps_dw_when_the_player_turned_it_off(on_a_deck):
    assert _probe(data={"steam_deck_mode": False})._wanted_family() == "dwproton"


def test_a_runner_the_profile_names_wins(on_a_deck):
    assert _probe(profile={"runner": "dwproton"})._wanted_family() == "dwproton"


def test_off_a_deck_the_backend_is_unchanged(monkeypatch, modern_vulkan):
    monkeypatch.setattr(steamdeck, "detected", lambda *a, **k: False)
    assert _probe(data={"steam_deck_mode": True})._wanted_family() == "dwproton"


# ---- display ---------------------------------------------------------------------------
def _display_probe(profile=None, data=None, default_display="x11"):
    from nadare.backends.winegame_parts.launching import LaunchingMixin
    from nadare.backends.winegame_parts.runner import RunnerMixin

    class Probe(LaunchingMixin, RunnerMixin):
        pass

    probe = Probe.__new__(Probe)
    probe.kind = AZUR
    probe.default_display = default_display
    probe.ctx = type("Ctx", (), {"profile": profile or {}, "config": _Config(data or {})})()
    return probe


def test_deck_mode_asks_for_native_wayland(on_a_deck, monkeypatch):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("PROTON_ENABLE_WAYLAND", raising=False)
    probe = _display_probe()
    assert probe._wayland_default() == "1"
    assert probe._display_in_use() == "wayland"
    assert probe._display_source() == "Steam Deck mode"


def test_a_display_the_profile_names_wins(on_a_deck):
    assert _display_probe(profile={"display": "x11"})._wayland_default() == "0"


def test_deck_mode_off_keeps_the_games_default(on_a_deck):
    assert _display_probe(data={"steam_deck_mode": False})._wayland_default() == "0"


@pytest.mark.parametrize("kind", ["stove-czn", "launcher-nikke", "direct-nte", "stellasora-yostar"])
def test_other_games_keep_their_display_on_a_deck(on_a_deck, kind):
    probe = _display_probe()
    probe.kind = kind
    assert probe._wayland_default() == "0"


def test_other_games_keep_their_runner_on_a_deck(on_a_deck):
    assert _probe(kind="wine")._wanted_family() == "dwproton"


def test_off_a_deck_the_display_is_unchanged(monkeypatch):
    monkeypatch.setattr(steamdeck, "detected", lambda *a, **k: False)
    assert _display_probe()._wayland_default() == "0"


# ---- Settings --------------------------------------------------------------------------
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _settings(monkeypatch, tmp_path, is_deck, data=None):
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from nadare.core.config import Config
    from nadare.gui.settings import SettingsPage

    QApplication.instance() or QApplication([])
    monkeypatch.setattr(steamdeck, "detected", lambda *a, **k: is_deck)
    config = Config.load(tmp_path / "config.json")
    config.data.update(data or {})
    panel = SettingsPage()
    panel.load_app_only(config)
    return panel, config


def test_settings_hide_the_switch_off_a_deck(monkeypatch, tmp_path):
    panel, _config = _settings(monkeypatch, tmp_path, is_deck=False)
    assert panel.steam_deck_mode.isHidden()


def test_settings_show_it_checked_on_a_deck(monkeypatch, tmp_path):
    panel, _config = _settings(monkeypatch, tmp_path, is_deck=True)
    assert not panel.steam_deck_mode.isHidden()
    assert panel.steam_deck_mode.isChecked()


def test_settings_store_the_choice_only_when_changed(monkeypatch, tmp_path):
    panel, _config = _settings(monkeypatch, tmp_path, is_deck=True)
    draft: dict = {}
    panel._store_app_settings(draft)
    assert "steam_deck_mode" not in draft  # following the default is not a choice
    panel.steam_deck_mode.setChecked(False)
    panel._store_app_settings(draft)
    assert draft["steam_deck_mode"] is False


# ---- runner usage ----------------------------------------------------------------------
def test_on_a_deck_azurs_ge_pin_counts_as_in_use(tmp_path, monkeypatch, modern_vulkan):
    # The runner list must not call the GE build Azur plays on "unused" on a Deck. The setting
    # is not known here, so both pins count: neither may look free while Azur could need it.
    from runner_layout import make_runner as make_runner_layout

    folder = tmp_path / "runners"
    folder.mkdir()
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: folder)
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    ge = make_runner_layout(folder / f"{runners.RUNNERS['ge'].tested[0]}-x86_64")
    dw = make_runner_layout(folder / f"{runners.RUNNERS['dwproton'].tested[0]}-x86_64")
    profiles = {"azur": {"backend": AZUR}}
    monkeypatch.setattr(steamdeck, "detected", lambda *a, **k: True)
    usage = runners.runner_usage(profiles)
    assert usage[str(ge)] == ["azur"] and usage[str(dw)] == ["azur"]
    monkeypatch.setattr(steamdeck, "detected", lambda *a, **k: False)
    usage = runners.runner_usage(profiles)
    assert usage[str(ge)] == [] and usage[str(dw)] == ["azur"]
