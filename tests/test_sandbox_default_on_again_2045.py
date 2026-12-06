# SPDX-License-Identifier: GPL-3.0-or-later
"""#2045: the games whose own downloader checks free space start in the Sandbox again.

The Sandbox's hidden home folder used to be a small in-memory disk, and the in-game downloaders
of Azur Promilia, Heaven Burns Red, Stella Sora and Zenless Zone Zero read its size as the
game's free space and stopped, so these games started with the Sandbox off (#2049, #2137). The
hidden folders are now empty folders on the real disk (#2139), so these games are on by default
like every other game. A player who turned the switch off keeps it off.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from _backend_helpers import make_context

from nadare.core import backends, gamesandbox

ON_AGAIN = ("azurpromilia-jp-yostar", "hbr-yostar", "stellasora-yostar", "direct-zzz")


@pytest.fixture
def production_default(monkeypatch):
    """The suite turns every default off for older tests; use the shipped one here."""
    monkeypatch.setattr(gamesandbox, "DEFAULT_ON", True)


def _sandbox_option(kind: str):
    return next(o for o in backends.get(kind).options if o.key == "secure_mode")


@pytest.mark.parametrize("kind", ON_AGAIN)
def test_the_game_offers_the_sandbox_and_starts_with_it_on(kind):
    cls = backends.get(kind)
    assert cls.supports_secure_mode is True
    assert not getattr(cls, "sandbox_required", False)
    assert backends.sandbox_default(kind) is True


@pytest.mark.parametrize("kind", ON_AGAIN)
def test_the_settings_switch_shows_the_same_default_as_other_games(kind):
    option = _sandbox_option(kind)
    assert option.kind == "bool" and option.default is True
    assert option.help == _sandbox_option("arknights-yostar").help
    assert "free space" not in option.help


@pytest.mark.parametrize("kind", ON_AGAIN)
def test_an_untouched_profile_runs_in_the_sandbox(tmp_path, production_default, kind):
    cls = backends.get(kind)
    backend = cls(make_context(tmp_path, kind, {}))
    assert gamesandbox.choice(backend.ctx.profile) is None
    assert backend.secure_mode_enabled() is True


@pytest.mark.parametrize("kind", ON_AGAIN)
def test_a_player_who_turned_it_off_keeps_it_off(tmp_path, production_default, kind):
    cls = backends.get(kind)
    backend = cls(make_context(tmp_path, kind, {"secure_mode": False}))
    assert backend.secure_mode_enabled() is False


def test_no_game_is_left_off_for_the_free_space_reason():
    from nadare.core import sandboxed

    assert not hasattr(sandboxed, "FREE_SPACE_SANDBOX_HELP")


def test_arknights_keeps_the_sandbox_on_by_default():
    assert backends.sandbox_default("arknights-yostar") is True
    assert _sandbox_option("arknights-yostar").default is True


def test_duet_night_abyss_still_always_runs_in_the_sandbox(tmp_path, production_default):
    cls = backends.get("direct-dna")
    assert cls.sandbox_required is True
    backend = cls(make_context(tmp_path, "direct-dna", {"secure_mode": False}))
    assert backend.secure_mode_enabled() is True


# ---- Settings must not save a Sandbox answer the player never gave ---------------------
@pytest.fixture(scope="module")
def qapp():
    try:
        from PyQt6.QtWidgets import QApplication
    except Exception:  # noqa: BLE001 - only when PyQt6 is missing
        pytest.skip("PyQt6 is not importable in this interpreter")
    app = QApplication.instance() or QApplication([])
    yield app


def _settings(tmp_path, kind: str):
    from nadare.core.config import Config
    from nadare.gui.settings import SettingsPage

    config = Config.load(tmp_path / "config.json")
    config.add_profile("game", backend=kind)
    page = SettingsPage()
    page.load(config, "game")
    return config, page


@pytest.mark.parametrize("kind", ON_AGAIN)
def test_saving_settings_leaves_an_untouched_switch_unsaved(tmp_path, qapp, kind):
    config, page = _settings(tmp_path, kind)
    try:
        assert page.option_widget("secure_mode").isChecked() is True
        page.save()
        assert "secure_mode" not in config.profile("game")
        assert "secure_mode" not in config.profile("game").get("extra", {})
    finally:
        page.deleteLater()


@pytest.mark.parametrize("kind", ON_AGAIN)
def test_turning_the_switch_off_in_settings_is_saved(tmp_path, qapp, kind):
    config, page = _settings(tmp_path, kind)
    try:
        page.option_widget("secure_mode").setChecked(False)
        page.save()
        assert gamesandbox.choice(config.profile("game")) is False
    finally:
        page.deleteLater()
