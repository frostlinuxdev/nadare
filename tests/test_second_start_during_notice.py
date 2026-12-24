# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A game shortcut used while a start-up notice is open must still open that game (#2816)."""

from __future__ import annotations

import sys

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QMessageBox

from nadare import gui
from nadare.core import imagecodec
from nadare.core import logging as nadare_logging
from nadare.core.config import Config
from nadare.gui import single_instance, workers


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


def test_a_game_shortcut_during_a_start_up_notice_opens_the_game(tmp_path, monkeypatch, qapp):
    instances = []

    class FakeInstance(QObject):
        activation_requested = pyqtSignal()
        profile_requested = pyqtSignal(str)
        activation_token_received = pyqtSignal(str)

        def __init__(self, **_kwargs):
            super().__init__()
            instances.append(self)

        def start(self):
            return True

    opened: list[str] = []
    window = QObject()
    monkeypatch.setattr(single_instance, "SingleInstance", FakeInstance)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(nadare_logging, "install_stack_dump", lambda: None)
    monkeypatch.setattr(workers, "wait_detached", lambda _ms: True)
    monkeypatch.setattr(imagecodec, "close", lambda: True)
    monkeypatch.setattr(gui, "_install_signal_handlers", lambda _w: {})
    monkeypatch.setattr(gui, "_application", lambda: type("App", (), {"exec": lambda _s: 0})())
    monkeypatch.setattr(gui, "open_window", lambda *_a, **_k: window)
    monkeypatch.setattr(gui, "_startup_notes", lambda _cfg: ["a note"])
    monkeypatch.setattr(gui, "_activate", lambda _w: opened.append("window"))
    monkeypatch.setattr(gui, "_show_profile", lambda _w, name: opened.append(name))

    def box(*_args):
        instances[0].activation_requested.emit()
        instances[0].profile_requested.emit("genshin")

    monkeypatch.setattr(QMessageBox, "information", box)
    assert gui.run(Config.load(tmp_path / "config.json")) == 0
    assert opened == ["window", "genshin"]
