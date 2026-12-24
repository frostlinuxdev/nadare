# SPDX-License-Identifier: GPL-3.0-or-later
"""#2583: opening a game page runs the full update check even after a library check.

Only the full (``game_page``) check finds a predownload. The background poll runs the quick
``library`` check about every 15 minutes; it must not count as a full check, or opening the
page lands inside the page interval and the Predownload button never appears.
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from nadare.core.config import Config

GAME = "sample"


@pytest.fixture(scope="module")
def qapp():
    try:
        from PyQt6.QtWidgets import QApplication
    except Exception as exc:  # noqa: BLE001 - no GUI extras in this interpreter
        pytest.skip(f"PyQt6 is not importable: {exc}")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(tmp_path, qapp, monkeypatch):
    from nadare.gui.main_window import MainWindow

    config = Config.load(tmp_path / "config.json")
    config.add_profile(GAME, backend="stellasora-yostar")
    config.add_profile("other", backend="stellasora-yostar")
    config.data["check_updates"] = True
    # No status worker from the constructor: pytest-qt runs pending events between this fixture
    # and the test, so on a slow machine its result started the page check before the test did.
    monkeypatch.setattr(MainWindow, "_start", lambda *args, **kwargs: False)
    win = MainWindow(config)
    win._update_checked.clear()
    monkeypatch.setattr(win.controller, "is_busy", lambda p: False)
    monkeypatch.setattr(
        type(win), "_maybe_start_check_update", type(win)._real_maybe_start_check_update
    )
    win.started = []

    def start(profile, op, payload=None, silent=False):
        win.started.append((profile, op, payload))
        return True

    monkeypatch.setattr(win, "_start", start)
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


def _checks(win, mode):
    return [p for p, op, payload in win.started if op == "check_update" and payload == mode]


def _start_check(win, profile=GAME):
    """Start the check, or fail naming every condition that can refuse it.

    It has refused on a CI worker that had run many other files, and never alone, so the
    failure itself must say which condition was left set.
    """
    if win._maybe_start_check_update(profile):
        return
    full = profile == win._current_profile
    pytest.fail("the check did not start: " + repr({
        "profile": win.config.profiles.get(profile),
        "check_updates": win.config.data.get("check_updates"),
        "due": win._version_due(profile, time.time(), full=full),
        "last": (win._full_checked if full else win._update_checked).get(profile),
        "retry": win._update_retry.get(profile),
        "snapshot": win._snapshots.get(profile),
        "exiting": win._auto_exiting(),
        "playing": win._auto_playing(),
        "launching": win.controller.launching_profiles(),
        "busy": dict(win._busy),
        "paused": win.controller.paused_operation(profile),
        "predownload_busy": win.predownloads.is_busy(profile),
        "started": win.started,
        "patched": type(win)._maybe_start_check_update is type(win)._real_maybe_start_check_update,
    }))


def _library_check_done(win, profile=GAME):
    win._current_profile = "other"
    _start_check(win, profile)
    assert _checks(win, "library") == [profile]
    win._on_result(profile, "check_update", time.time())


def test_a_library_check_does_not_hold_back_the_page_check(window):
    _library_check_done(window)

    window._current_profile = GAME
    window._after_status(GAME)

    assert _checks(window, "game_page") == [GAME]


def test_reopening_the_page_within_fifteen_minutes_checks_once(window):
    window._current_profile = GAME
    window._after_status(GAME)
    window._on_result(GAME, "check_update", time.time())
    window._after_status(GAME)
    assert _checks(window, "game_page") == [GAME]


def test_a_full_check_also_counts_as_the_library_check(window):
    window._current_profile = GAME
    window._after_status(GAME)
    window._on_result(GAME, "check_update", time.time())

    window._current_profile = "other"
    assert not window._maybe_start_check_update(GAME)
    assert _checks(window, "library") == []


def test_the_page_check_is_due_again_after_fifteen_minutes(window, monkeypatch):
    from nadare.gui import main_window as mw

    window._current_profile = GAME
    window._after_status(GAME)
    window._on_result(GAME, "check_update", time.time() - mw.PAGE_UPDATE_CHECK_INTERVAL - 1)
    _library_check_done(window)

    window._current_profile = GAME
    window._after_status(GAME)
    assert _checks(window, "game_page") == [GAME, GAME]


def test_a_failed_check_keeps_the_retry_backoff(window):
    window._current_profile = GAME
    window._after_status(GAME)
    window._version_failed(GAME)
    window._after_status(GAME)
    assert _checks(window, "game_page") == [GAME]


def test_missing_result_does_not_promote_next_library_check(window):
    window._current_profile = GAME
    _start_check(window)
    window._update_checked.clear()
    _library_check_done(window)
    assert GAME not in window._full_check_running
    assert window._full_checked[GAME] < window._update_checked[GAME]


def test_removed_profile_forgets_full_check(window):
    window._current_profile = GAME
    _start_check(window)
    window._operation_generations[(GAME, "check_update")] = window._profile_generation(GAME)
    window.config.remove_profile(GAME)
    window.refresh_library()
    window._on_result(GAME, "check_update", time.time())
    assert GAME not in window._full_checked
    assert GAME not in window._update_checked
    assert GAME not in window._full_check_running


def test_cancelled_check_releases_page(window):
    window._current_profile = GAME
    _start_check(window)
    window._on_cancelled(GAME, "check_update")
    assert GAME not in window._full_check_running
    assert window._maybe_start_check_update(GAME)
