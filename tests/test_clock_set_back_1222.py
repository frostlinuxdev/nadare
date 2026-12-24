# SPDX-License-Identifier: GPL-3.0-or-later
"""A clock that is set back must not stop update checks or keep a crash record alive.

A computer that shares its clock with Windows can start hours ahead and be corrected once the
network is up. Any waiting time noted before that lies hours in the future afterwards.
"""

from __future__ import annotations

import pytest
from test_cpdd_fallback_2131 import TOOL
from test_predownload_page_check_2583 import GAME, _checks, qapp, window  # noqa: F401

from nadare.core import externalpatch

HOURS = 8 * 3600
NOW = 1_800_000_000.0


@pytest.fixture
def clock(monkeypatch):
    import time

    at = {"now": NOW}
    monkeypatch.setattr(time, "time", lambda: at["now"])
    return at


def test_a_failed_check_is_retried_after_the_clock_goes_back(window, clock):  # noqa: F811
    window._current_profile = GAME
    window._version_failed(GAME)
    assert not window._maybe_start_check_update(GAME)

    clock["now"] -= HOURS
    assert window._maybe_start_check_update(GAME)
    assert _checks(window, "game_page") == [GAME]


def test_the_longest_retry_wait_is_still_kept(window, clock):  # noqa: F811
    window._current_profile = GAME
    for _ in range(8):
        window._version_failed(GAME)
    assert not window._maybe_start_check_update(GAME)
    clock["now"] += 15 * 60
    assert window._maybe_start_check_update(GAME)


def test_background_checks_go_on_after_the_clock_goes_back(window, clock, monkeypatch):  # noqa: F811
    from nadare.core.backends import Status

    monkeypatch.setattr(window, "_snapshots", {
        name: {"status": Status("installed", "ready")} for name in window.config.profiles
    })
    monkeypatch.setattr(window, "_auto_playing", lambda: False)
    window._current_profile = None
    window._poll_versions()
    assert len(window.started) == 1
    window._poll_versions()
    assert len(window.started) == 1  # one game per two seconds

    clock["now"] -= HOURS
    window._poll_versions()
    assert len(window.started) == 2


def test_a_crash_record_dated_ahead_of_the_clock_does_not_count():
    tag = "patcher-v0.6.30"
    history = externalpatch.ToolHistory(bad={tag: tag}, bad_at={tag: NOW + HOURS})
    assert history.skipped(TOOL, tag, now=NOW) == ()
    assert history.skipped(TOOL, tag, now=NOW + HOURS) == (tag,)
