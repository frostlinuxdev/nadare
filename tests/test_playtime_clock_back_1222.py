# SPDX-License-Identifier: GPL-3.0-or-later
"""The clock set back while a game runs (another system on the computer kept local time, then the
network corrected it): the time played before and after the change is counted."""

from __future__ import annotations

import pytest

from nadare.core import playtime

HOUR = 3600.0


def _beats(first: float, last: float) -> None:
    now = first
    while now <= last:
        playtime.seen("wuwa", now=now)
        now += 30.0


def test_time_before_and_after_the_change_is_counted() -> None:
    playtime.start("wuwa", now=10 * HOUR)
    _beats(10 * HOUR + 30, 11 * HOUR)  # one hour, then the clock goes back two
    _beats(9 * HOUR, 9.5 * HOUR)
    playtime.end("wuwa", now=9.5 * HOUR)

    assert playtime.total("wuwa", now=9.5 * HOUR) == pytest.approx(1.5 * HOUR)


def test_the_open_session_shows_what_was_played() -> None:
    playtime.start("wuwa", now=10 * HOUR)
    _beats(10 * HOUR + 30, 11 * HOUR)

    assert playtime.total("wuwa", now=9 * HOUR) == pytest.approx(HOUR)


def test_a_game_ended_right_after_the_change_keeps_its_time() -> None:
    playtime.start("wuwa", now=10 * HOUR)
    _beats(10 * HOUR + 30, 11 * HOUR)
    playtime.end("wuwa", now=9 * HOUR)

    assert playtime.total("wuwa", now=9 * HOUR) == pytest.approx(HOUR)
    assert playtime.sessions("wuwa")[-1]["end"] is not None


def test_a_session_left_open_ahead_of_the_clock_is_closed() -> None:
    playtime.start("wuwa", now=10 * HOUR)
    _beats(10 * HOUR + 30, 11 * HOUR)

    assert playtime.recover(now=9 * HOUR) == ["wuwa"]
    assert playtime.total("wuwa", now=9 * HOUR) == pytest.approx(HOUR)


def test_a_small_correction_keeps_one_session() -> None:
    playtime.start("wuwa", now=1000.0)
    playtime.seen("wuwa", now=1030.0)
    playtime.seen("wuwa", now=1028.0)
    playtime.end("wuwa", now=1060.0)

    assert len(playtime.sessions("wuwa")) == 1
    assert playtime.total("wuwa", now=1060.0) == pytest.approx(60.0)
