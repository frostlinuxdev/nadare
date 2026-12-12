# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings checkbox for the Sandbox's Steam Runtime (#2397, follows #2395).

The setting ``sandbox_steam_runtime`` only matters for the Flatpak Sandbox, so the checkbox is
shown in the Flatpak only. It is off by default; Save writes it to the config.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import sandbox, steamrtbox
from nadare.core.config import TOP_DEFAULTS, Config
from nadare.gui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


def _window(tmp_path, qapp, monkeypatch, *, flatpak: bool, **settings):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: flatpak)
    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.data.update(settings)
    config.add_profile("wuwa", backend="wine", title="Wuthering Waves")
    window = MainWindow(config)
    window.show()
    qapp.processEvents()
    return window


def _teardown(window, qapp):
    window._close_requested_by_signal = True
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_the_setting_is_off_by_default():
    assert TOP_DEFAULTS[steamrtbox.CONFIG_KEY] is False


def test_in_the_flatpak_the_checkbox_is_shown_and_saved(tmp_path, qapp, monkeypatch):
    window = _window(tmp_path, qapp, monkeypatch, flatpak=True)
    try:
        window.open_settings()
        page = window.settings
        box = page.sandbox_steam_runtime
        assert not box.isHidden()
        assert not box.isChecked()
        box.setChecked(True)
        page.save()
        assert window.config.data[steamrtbox.CONFIG_KEY] is True
        assert Config.load(tmp_path / "config.json").data[steamrtbox.CONFIG_KEY] is True
        assert steamrtbox.wanted(Config.load(tmp_path / "config.json").data)
    finally:
        _teardown(window, qapp)


def test_a_saved_choice_is_shown_and_can_be_turned_off(tmp_path, qapp, monkeypatch):
    monkeypatch.delenv(steamrtbox.ENV_SWITCH, raising=False)
    window = _window(tmp_path, qapp, monkeypatch, flatpak=True, sandbox_steam_runtime=True)
    try:
        window.open_settings()
        page = window.settings
        assert page.sandbox_steam_runtime.isChecked()
        page.sandbox_steam_runtime.setChecked(False)
        page.save()
        data = Config.load(tmp_path / "config.json").data
        assert data[steamrtbox.CONFIG_KEY] is False
        assert not steamrtbox.wanted(data)
    finally:
        _teardown(window, qapp)


def test_outside_the_flatpak_the_checkbox_is_hidden(tmp_path, qapp, monkeypatch):
    window = _window(tmp_path, qapp, monkeypatch, flatpak=False)
    try:
        window.open_settings()
        assert window.settings.sandbox_steam_runtime.isHidden()
    finally:
        _teardown(window, qapp)
