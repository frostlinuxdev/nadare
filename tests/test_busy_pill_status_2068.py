# SPDX-License-Identifier: GPL-3.0-or-later
"""A status probe result must not replace the pill of a running operation (#2068).

The controller cancels a background status probe when a user operation starts, but the
probe can already have queued its result. That result used to land after the busy pill
was painted and put the idle state back on the page until the operation's own first
event repainted it: a flicker at job start.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication, QMessageBox
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.core.events import Event
from nadare.gui.main_window import MainWindow


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.data.update(check_updates=False, check_notices=False)
    config.add_profile("alpha", backend="wine", title="Alpha")
    monkeypatch.setattr(MainWindow, "_probe_all", lambda self: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    win = MainWindow(config)
    started: list[tuple[str, str]] = []
    monkeypatch.setattr(
        win,
        "_start",
        lambda profile, operation, *a, **k: started.append((profile, operation)) or False,
    )
    monkeypatch.setattr(win, "_notify_finished", lambda *a, **k: None)
    monkeypatch.setattr(win, "_maybe_offer_runner_cleanup", lambda: None)
    monkeypatch.setattr(win, "_maybe_offer_quality_cleanup", lambda *a, **k: None)
    win.open_game("alpha")
    yield win, started
    win.close()
    win.deleteLater()
    app.processEvents()


@pytest.mark.parametrize(
    ("operation", "pill"),
    [
        ("install", "INSTALLING"),
        ("update", "UPDATING"),
        ("repair", "REPAIRING"),
        ("run_external_tool", "TRANSLATING"),
    ],
)
def test_a_status_result_landing_while_busy_keeps_the_busy_pill(window, operation, pill):
    win, _started = window
    win._on_result("alpha", "status", Status("installed"))
    assert win.game.badge.text() == "READY"

    # The backend reports the queued user operation: the page is busy at once.
    win._on_busy("alpha", operation, True)
    assert win.game.badge.text() == pill

    # The result of the probe that was just cancelled still reaches the window.
    win._on_result("alpha", "status", Status("installed", version="293"))

    assert win.game.badge.text() == pill, "a cancelled probe put the idle state back"
    assert win.game.badge.isVisibleTo(win.game), "the busy pill was hidden"
    assert win.game.badge.toolTip() == ""


def test_a_status_result_while_busy_still_updates_the_library(window):
    win, _started = window
    win._on_result("alpha", "status", Status("not_installed"))
    assert win.library._cards["alpha"].badge.text() == "NOT INSTALLED"

    win._on_busy("alpha", "install", True)
    win._on_result("alpha", "status", Status("installed", version="293"))

    # The page keeps its busy pill, but the new status is still stored and shown in the
    # list once the operation ends (a running operation outranks the status there too).
    assert win.game.badge.text() == "INSTALLING"
    assert win.library._cards["alpha"].badge.text() == "INSTALLING"
    assert win.library._statuses["alpha"].version == "293"
    win._on_busy("alpha", "install", False)
    assert win.library._cards["alpha"].badge.text() == "READY"


def test_a_status_result_when_nothing_runs_still_sets_the_pill(window):
    win, _started = window
    win._on_result("alpha", "status", Status("installed"))
    assert win.game.badge.text() == "READY"

    win._on_result("alpha", "status", Status("error", message="could not check the game"))
    assert win.game.badge.text() == "ERROR"


def test_the_pill_follows_the_newest_status_once_the_operation_ends(window):
    win, _started = window
    win._on_result("alpha", "status", Status("installed", version="292"))
    assert win.game.version_label.text() == "v292"
    win._on_busy("alpha", "update", True)
    win._on_result("alpha", "status", Status("installed", version="293"))  # the cancelled probe

    win._on_busy("alpha", "update", False)
    win._on_succeeded("alpha", "update", 0)

    assert win.game.badge.text() == "READY"
    # The page did take the fresh status while busy: only its pill was held back.
    assert win.game.version_label.text() == "v293"


def test_a_failure_still_replaces_the_busy_pill_at_once(window):
    win, _started = window
    win._on_result("alpha", "status", Status("installed"))
    win._on_busy("alpha", "launch", True)
    assert win.game.badge.text() == "PLAYING"

    win._on_event("alpha", Event("error", "Could not start"))

    # An error is not an idle state: a failed launch must stop saying PLAYING now.
    assert win.game.badge.text() == "ERROR"


def test_a_running_launch_still_says_now_playing_on_the_page(window):
    win, _started = window
    win._on_result("alpha", "status", Status("installed"))
    win._on_busy("alpha", "launch", True)
    assert win.game.badge.text() == "PLAYING"

    win._on_event("alpha", Event("game_running"))

    # The synthesized "running" status still feeds the page: only the pill is kept.
    assert win.game.badge.text() == "PLAYING"
    assert win.game.kicker.text() == "NOW PLAYING"
    assert win.game.kicker.isVisibleTo(win.game)
