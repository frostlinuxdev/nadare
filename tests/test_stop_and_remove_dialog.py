# SPDX-License-Identifier: GPL-3.0-or-later
"""Stop and remove: the Remove question opens when the job ends, not when a button is pressed.

Input already on its way must not answer it, and a second CANCEL meanwhile must not ask again.
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QMessageBox
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.config import Config
from nadare.gui import clickguard
from nadare.gui.main_window import MainWindow
from nadare.gui.workers import BackendController


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(tmp_path: Path, qapp, monkeypatch):
    monkeypatch.setattr(BackendController, "start", lambda *a, **k: True)
    monkeypatch.setattr(clickguard, "hold_ms", lambda: 300)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("wuwa", backend="direct-wuwa", title="Wuthering Waves")
    config.save()
    win = MainWindow(config)
    win.open_game("wuwa")
    yield win
    win._busy.clear()
    win.close()
    win.deleteLater()
    qapp.processEvents()


def _press(box: QMessageBox, how: str) -> None:
    if how == "click":
        QTest.mouseClick(box.defaultButton(), Qt.MouseButton.LeftButton)
    elif how == "enter":
        QTest.keyClick(box, Qt.Key.Key_Return)
    else:
        QTest.keyClick(box, Qt.Key.Key_Escape)


@pytest.mark.parametrize("how", ["click", "enter", "escape"])
def test_input_already_on_its_way_does_not_answer_the_remove_question(
    window, monkeypatch, how
):
    seen: list[bool] = []

    def ask(box: QMessageBox) -> QMessageBox.StandardButton:
        box.show()
        _press(box, how)
        seen.append(box.isVisible())
        QTest.qWait(500)
        _press(box, how)
        seen.append(box.isVisible())
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "exec", ask)
    window._remove_after_cancel.add("wuwa")
    window._on_cancelled("wuwa", "install")
    assert seen == [True, False]  # held at first, answered as usual a moment later


def test_a_second_cancel_while_stopping_to_remove_does_not_ask_again(window, monkeypatch):
    asked = []
    cancelled = []
    monkeypatch.setattr(window.controller, "running_operation", lambda p: "install")
    monkeypatch.setattr(window.controller, "paused_operation", lambda p: "")
    monkeypatch.setattr(window.controller, "waiting_operation", lambda p: "")
    monkeypatch.setattr(window.controller, "cancel", cancelled.append)
    monkeypatch.setattr(
        window, "_ask_cancel_choice", lambda *a: asked.append(a) or "remove"
    )
    window._on_cancel()
    window._on_cancel()
    assert len(asked) == 1
    assert cancelled == ["wuwa"]


def test_the_window_says_it_is_stopping(window, monkeypatch):
    said = []
    monkeypatch.setattr(window.controller, "running_operation", lambda p: "install")
    monkeypatch.setattr(window.controller, "cancel", lambda p: None)
    monkeypatch.setattr(window, "_ask_cancel_choice", lambda *a: "remove")
    monkeypatch.setattr(window, "_set_side_status", said.append)
    window._on_cancel()
    assert said == ["Stopping · Wuthering Waves"]
