# SPDX-License-Identifier: GPL-3.0-or-later
"""#2045: the Sandbox's hidden home folder is a small in-memory disk, and Yostar's in-game
downloader reads its free space as the game's. Azur Promilia stops at "Disk space
insufficient", and Zenless Zone Zero's resource download asks to free up space the disk has.
Until the Sandbox reports the real free space, the games whose own downloader checks it start
with the Sandbox off. A player who turned it on keeps it on.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from _backend_helpers import make_context

from nadare.core import backends, gamesandbox

OFF_BY_DEFAULT = ("azurpromilia-jp-yostar", "hbr-yostar", "stellasora-yostar", "direct-zzz")


@pytest.fixture
def production_default(monkeypatch):
    """The suite turns every default off for older tests; use the shipped one here."""
    monkeypatch.setattr(gamesandbox, "DEFAULT_ON", True)


def _sandbox_option(kind: str):
    return next(o for o in backends.get(kind).options if o.key == "secure_mode")


@pytest.mark.parametrize("kind", OFF_BY_DEFAULT)
def test_the_game_still_offers_the_sandbox_but_starts_with_it_off(kind):
    cls = backends.get(kind)
    assert cls.supports_secure_mode is True
    assert cls.sandbox_default_on is False
    assert not getattr(cls, "sandbox_required", False)
    assert backends.sandbox_default(kind) is False


@pytest.mark.parametrize("kind", OFF_BY_DEFAULT)
def test_the_settings_switch_shows_the_same_default_and_says_why(kind):
    option = _sandbox_option(kind)
    assert option.kind == "bool" and option.default is False
    assert "home folder" in option.help and "network" in option.help
    assert "free space" in option.help


@pytest.mark.parametrize("kind", OFF_BY_DEFAULT)
def test_an_untouched_profile_runs_without_the_sandbox(tmp_path, production_default, kind):
    cls = backends.get(kind)
    backend = cls(make_context(tmp_path, kind, {}))
    assert gamesandbox.choice(backend.ctx.profile) is None
    assert backend.secure_mode_enabled() is False


@pytest.mark.parametrize("kind", OFF_BY_DEFAULT)
def test_a_player_who_turned_it_on_keeps_it(tmp_path, production_default, kind):
    cls = backends.get(kind)
    backend = cls(make_context(tmp_path, kind, {"secure_mode": True}))
    assert backend.secure_mode_enabled() is True
    assert backend._sandbox_insisted() is True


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


@pytest.mark.parametrize("kind", OFF_BY_DEFAULT)
def test_saving_settings_leaves_an_untouched_switch_unsaved(tmp_path, qapp, kind):
    config, page = _settings(tmp_path, kind)
    try:
        assert page.option_widget("secure_mode").isChecked() is False
        page.save()
        assert "secure_mode" not in config.profile("game")
        assert "secure_mode" not in config.profile("game").get("extra", {})
    finally:
        page.deleteLater()


@pytest.mark.parametrize("kind", OFF_BY_DEFAULT)
def test_turning_the_switch_on_in_settings_is_saved(tmp_path, qapp, kind):
    config, page = _settings(tmp_path, kind)
    try:
        page.option_widget("secure_mode").setChecked(True)
        page.save()
        assert gamesandbox.choice(config.profile("game")) is True
    finally:
        page.deleteLater()
