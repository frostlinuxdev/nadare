# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The failure box comes after everything else a failed operation does (#2807).

The box waits for the player. Work placed after it came too late when nobody was there, and hit
the operation that Retry had just started when somebody was.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QApplication, QMessageBox

from nadare.core.config import Config
from nadare.gui import notify
from nadare.gui.main_window import MainWindow


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.add_profile("alpha", backend="wine", title="Alpha")
    config.add_profile("beta", backend="wine", title="Beta")
    win = MainWindow(config)
    win.started = []

    def start(profile, operation, payload=None):
        win.started.append((profile, operation))
        if operation == "launch":
            win.controller._launches.add(profile)
            win.controller._launch_ended.discard(profile)
        return True

    win.controller.start = start
    win._current_profile = "alpha"
    win.sent = []
    monkeypatch.setattr(notify, "send", lambda summary, body="": win.sent.append(summary) or True)
    yield win
    win.controller._launches.clear()
    win.close()
    win.deleteLater()
    app.processEvents()


def test_the_desktop_hears_of_a_failure_while_the_box_is_still_open(window, monkeypatch):
    seen = []
    monkeypatch.setattr(window.game, "show_error", lambda *a, **k: seen.append(list(window.sent)))
    window._on_failed("alpha", "update", "disk full")
    assert seen == [["Alpha could not be updated"]]


def test_the_same_for_a_game_that_is_not_on_screen(window, monkeypatch):
    seen = []
    monkeypatch.setattr(window, "_warn_with_logs", lambda *a: seen.append(list(window.sent)))
    window._on_failed("beta", "update", "disk full")
    assert seen == [["Beta could not be updated"]]


def test_a_game_started_with_retry_still_counts_as_running(window, monkeypatch):
    monkeypatch.setattr(
        window.game, "show_error", lambda *a, **k: window._start("alpha", "launch")
    )
    window.controller._launches.add("alpha")
    window._on_failed("alpha", "launch", "Could not start")
    assert window.controller.launching_profiles() == ["alpha"]


def test_a_retried_install_is_not_marked_as_failed(window, monkeypatch):
    def retry(*_args, **_kwargs):
        window._start("alpha", "install")
        window._on_busy("alpha", "install", True)
        window.badge = window.game.badge.text()

    monkeypatch.setattr(window.game, "show_error", retry)
    window._on_failed("alpha", "install", "disk full")
    assert window.game.badge.text() == window.badge
    assert window.started[-1] == ("alpha", "install")


def test_retry_stays_offered(window, monkeypatch):
    offered = []
    monkeypatch.setattr(
        window.game, "show_error", lambda *a, **k: offered.append(k.get("retry_op"))
    )
    window._on_busy("alpha", "launch", True)
    window._on_busy("alpha", "launch", False)
    window._on_failed("alpha", "launch", "Could not start")
    assert offered == ["launch"]


def test_a_failed_file_check_is_on_the_page_while_its_box_is_open(window, monkeypatch):
    seen = []

    def box(*_args):
        seen.append(window._snapshot("alpha")["status"].state)

    monkeypatch.setattr(QMessageBox, "warning", box)
    window._on_result("alpha", "verify", {"verified": False, "message": "two damaged"})
    assert seen == ["error"]
