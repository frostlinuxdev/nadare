# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Restarting for an update really closes Nadare, also when closing only hides the window."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtWidgets import QApplication
except Exception:  # pragma: no cover - optional GUI dependencies
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from test_gui_tray_2256 import _FakeTray, _teardown, _window

from nadare.core import artwork, selfupdate
from nadare.gui import steam_setup
from nadare.gui.main_window_parts import tray


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(artwork, "fetch", lambda *args, **kwargs: None)
    _FakeTray.available = True
    _FakeTray.made = []
    monkeypatch.setattr(tray, "QSystemTrayIcon", _FakeTray)
    win = _window(tmp_path, qapp)
    win.config.data[tray.KEEP_IN_TRAY_KEY] = True
    win._restart_target = Path("/opt/Nadare.AppImage")
    win.calls = []
    monkeypatch.setattr(selfupdate, "restart", lambda new: win.calls.append("restart"))
    monkeypatch.setattr(win, "_quit_app", lambda: win.calls.append("quit"))
    win.show()
    qapp.processEvents()
    yield win
    _teardown(win, qapp)


def test_the_restart_stops_the_work_before_it_quits(window, monkeypatch):
    stopped = []
    monkeypatch.setattr(window.predownloads, "shutdown", lambda **k: stopped.append(True))
    window._restart_now()
    assert window._closing
    assert stopped == [True]
    assert "restart" in window.calls and window.calls[-1] == "quit"


@pytest.mark.parametrize("hidden", [False, True])
def test_a_running_steam_step_can_stop_the_restart(window, monkeypatch, hidden):
    monkeypatch.setattr(steam_setup, "steps_running", lambda: 1)
    asked = []
    monkeypatch.setattr(window, "_ask_steam_step_close", lambda: asked.append(True))  # Cancel
    if hidden:
        window._hide_to_tray()
    window._restart_now()
    assert asked == [True]
    assert window.calls == []
    assert not window._closing
    assert window._keeps_in_tray()  # closing the window hides it again, as before


def test_the_move_to_the_flatpak_really_closes_nadare(window, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    from nadare.core import flatpakmove
    from nadare.gui.settings import SettingsPage

    monkeypatch.setattr(flatpakmove, "refusal", lambda *a, **k: None)
    monkeypatch.setattr(flatpakmove, "move", lambda *a, **k: ["Moved."])
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    page = window.findChild(SettingsPage)
    page._move_to_flatpak()
    QApplication.processEvents()
    assert window._closing
    assert not window._keeps_in_tray()
