# SPDX-License-Identifier: GPL-3.0-or-later
"""Python's garbage collector stays off while the whole app is restyled (#1024, #2832).

``QApplication.setStyleSheet`` walks a list of every widget and calls their ``changeEvent``.
Some of those are Python code, so the collector could start in the middle of the walk and free
a page that was dropped earlier: Qt then stepped onto a deleted widget and crashed.
"""

from __future__ import annotations

import gc
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtCore import QEvent
    from PyQt6.QtGui import QFont
    from PyQt6.QtWidgets import QApplication, QLabel
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.gui import theme

pytestmark = pytest.mark.usefixtures("restyle_safe")


class Watcher(QLabel):
    """Notes whether the collector could run while Qt tells this widget about a new style."""

    def __init__(self):
        super().__init__("text")
        self.collector_on: list[bool] = []

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self.collector_on.append(gc.isenabled())


@pytest.fixture
def qapp(monkeypatch):
    # Qt's own method: the suite's guard would hide a missing one in the app.
    monkeypatch.setattr(QApplication, "setStyleSheet", QApplication.setStyleSheet._app_method)
    app = QApplication.instance() or QApplication([])
    font, sheet = QFont(app.font()), app.styleSheet()
    yield app
    app.setFont(font)
    app.processEvents()
    app.setStyleSheet(sheet)


def test_the_collector_is_off_while_the_theme_is_applied(qapp):
    qapp.setStyleSheet("")
    label = Watcher()
    label.show()
    label.collector_on.clear()
    theme.apply_theme(qapp)
    assert label.collector_on and not any(label.collector_on)
    assert gc.isenabled()


def test_the_collector_is_off_while_a_new_text_size_is_applied(qapp):
    theme.apply_theme(qapp)
    label = Watcher()
    label.setStyleSheet(qapp.styleSheet())  # a window with its own copy, like the main window
    label.show()
    font = QFont(qapp.font())
    font.setPixelSize(31)
    qapp.setFont(font)
    label.collector_on.clear()
    qapp.processEvents()
    assert label.collector_on and not any(label.collector_on)
    assert gc.isenabled()


def test_a_collector_that_was_off_stays_off_and_an_error_turns_it_back_on():
    gc.disable()
    try:
        with theme.gc_paused():
            pass
        assert not gc.isenabled()
    finally:
        gc.enable()
    with pytest.raises(RuntimeError), theme.gc_paused():
        raise RuntimeError
    assert gc.isenabled()
