# SPDX-License-Identifier: GPL-3.0-or-later
"""#1944: the Prefix tools row in a Wine/Proton game's Settings (Advanced area)."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading
from types import SimpleNamespace

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtCore import QThreadPool
    from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from _parts_patch import patch_everywhere

from nadare.core.config import Config
from nadare.gui import settings as settings_mod
from nadare.gui.settings import SettingsPage


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


def _settle(qapp) -> None:
    QThreadPool.globalInstance().waitForDone(5000)
    for _ in range(5):
        qapp.processEvents()


def _load(tmp_path, qapp, kind: str, **profile):
    config = Config.load(tmp_path / "config.json")
    config.add_profile("sample", backend=kind, **profile)
    page = SettingsPage()
    page.load(config, "sample")
    _settle(qapp)
    return page, config


def test_a_wine_game_lists_the_four_tools_in_the_advanced_area(tmp_path, qapp):
    page, _ = _load(tmp_path, qapp, "wine", prefix=str(tmp_path / "pfx"))
    game_tab = page.tabs.widget(1)
    try:
        assert set(page._prefix_tool_buttons) == {"winecfg", "regedit", "cmd", "control"}
        assert not page._prefix_tool_buttons["winecfg"].isVisibleTo(game_tab)
        page.show_advanced.setChecked(True)
        for button in page._prefix_tool_buttons.values():
            assert button.isVisibleTo(game_tab)
            assert button.text()
    finally:
        page.deleteLater()
        qapp.processEvents()


def test_the_row_is_titled_and_only_on_prefix_backends(tmp_path, qapp):
    page, _ = _load(tmp_path, qapp, "steam")
    try:
        labels = [label.text() for label in page._options_host.findChildren(QLabel)]
        assert "Prefix tools" not in labels
        assert page._prefix_tool_buttons == {}
    finally:
        page.deleteLater()
        qapp.processEvents()

    page, _ = _load(tmp_path / "wine", qapp, "wine", prefix=str(tmp_path / "wine" / "pfx"))
    try:
        labels = [label.text() for label in page._options_host.findChildren(QLabel)]
        assert "Prefix tools" in labels
    finally:
        page.deleteLater()
        qapp.processEvents()


def test_each_button_starts_its_own_tool(tmp_path, qapp, monkeypatch):
    page, _ = _load(tmp_path, qapp, "wine", prefix=str(tmp_path / "pfx"))
    try:
        page.show_advanced.setChecked(True)
        calls: list[str] = []
        monkeypatch.setattr(page, "_run_prefix_tool", lambda tool: calls.append(tool))
        for tool in ("winecfg", "regedit", "cmd", "control"):
            page._prefix_tool_buttons[tool].click()
        assert calls == ["winecfg", "regedit", "cmd", "control"]
    finally:
        page.deleteLater()
        qapp.processEvents()


def test_the_buttons_wait_for_the_game_is_not_running_answer(tmp_path, qapp, monkeypatch):
    def create_backend(profile, config):
        return SimpleNamespace(
            status=lambda: SimpleNamespace(state="running"), run_prefix_tool=lambda name: 0
        )

    patch_everywhere(monkeypatch, settings_mod, "create_backend", create_backend)
    page, _ = _load(tmp_path, qapp, "wine", prefix=str(tmp_path / "pfx"))
    try:
        assert page._prefix_tool_buttons
        assert not any(button.isEnabled() for button in page._prefix_tool_buttons.values())
    finally:
        page.deleteLater()
        qapp.processEvents()


def _fake_backend(monkeypatch, run):
    def create_backend(profile, config):
        def tool(name):
            return run(name)

        return SimpleNamespace(run_prefix_tool=tool)

    patch_everywhere(monkeypatch, settings_mod, "create_backend", create_backend)


def test_the_tool_runs_off_the_gui_thread(tmp_path, qapp, monkeypatch):
    seen: dict[str, object] = {}

    def run(name):
        seen["thread"] = threading.current_thread()
        seen["name"] = name
        return 0

    _fake_backend(monkeypatch, run)
    page, _ = _load(tmp_path, qapp, "wine", prefix=str(tmp_path / "pfx"))
    try:
        page._run_prefix_tool("winecfg")
        _settle(qapp)
        assert seen["name"] == "winecfg"
        assert seen["thread"] is not threading.main_thread()
    finally:
        page.deleteLater()
        qapp.processEvents()


def test_a_refused_start_shows_the_message_not_a_traceback(tmp_path, qapp, monkeypatch):
    from nadare.core.backends import BackendError

    def refuse(name):
        raise BackendError("Stop the game before opening its Windows tools", 8)

    _fake_backend(monkeypatch, refuse)
    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *args, **kwargs: shown.append(args[2])
    )
    page, _ = _load(tmp_path, qapp, "wine", prefix=str(tmp_path / "pfx"))
    try:
        page._run_prefix_tool("winecfg")
        _settle(qapp)
        assert shown and "Stop the game" in shown[0]
        assert "Traceback" not in shown[0]
    finally:
        page.deleteLater()
        qapp.processEvents()
