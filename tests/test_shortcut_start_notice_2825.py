# SPDX-License-Identifier: GPL-3.0-or-later
"""#2825: a slow shortcut start says what it is doing until the game starts or fails."""

from __future__ import annotations

import threading

import pytest

from nadare import launchprogress
from nadare.core.events import Event


class Desk:
    def __init__(self):
        self.shown: list[tuple[str, str, int]] = []
        self.closed: list[int] = []
        self.up = threading.Event()

    def show(self, summary, body, replaces=0):
        self.shown.append((summary, body, replaces))
        self.up.set()
        return 7

    def close(self, number):
        self.closed.append(number)


@pytest.fixture
def desk(monkeypatch):
    desk = Desk()
    monkeypatch.setattr(launchprogress, "_show", desk.show)
    monkeypatch.setattr(launchprogress, "_close", desk.close)
    monkeypatch.setattr(launchprogress.launchnotice, "has_terminal", lambda: False)
    monkeypatch.setattr(launchprogress.launchnotice, "in_game_mode", lambda: False)
    return desk


class Context:
    def __init__(self):
        self.seen = []
        self.emit = self.seen.append


def test_a_slow_start_shows_the_step_and_goes_when_the_game_starts(desk):
    ctx = Context()
    with launchprogress.during(ctx, "Reverse: 1999", delay=0.01, every=0.01):
        ctx.emit(Event("step", "Installing the WebView2 Runtime into the prefix…"))
        assert desk.up.wait(5)
        ctx.emit(Event("step", "Reverse: 1999: launching reverse1999.exe"))
        assert desk.closed == [7]
        count = len(desk.shown)
        ctx.emit(Event("step", "something later"))
        assert len(desk.shown) == count
    summary, body, _ = desk.shown[-1]
    assert "Reverse: 1999" in summary
    assert "WebView2" in body
    assert [e.message for e in ctx.seen][-1] == "something later"  # events still pass through


def test_a_changed_step_replaces_the_notification(desk):
    ctx = Context()
    with launchprogress.during(ctx, "Game", delay=0.01, every=0.01):
        ctx.emit(Event("step", "one"))
        assert desk.up.wait(5)
        desk.up.clear()
        ctx.emit(Event("step", "two"))
        assert desk.up.wait(5)
    assert desk.shown[-1][1:] == ("two", 7)


def test_a_failed_start_takes_it_away(desk):
    ctx = Context()
    before = ctx.emit
    with (
        pytest.raises(RuntimeError),
        launchprogress.during(ctx, "Game", delay=0.01, every=0.01),
    ):
        assert desk.up.wait(5)
        raise RuntimeError("no")
    assert desk.closed == [7]
    assert ctx.emit == before


def test_a_quick_start_shows_nothing(desk):
    ctx = Context()
    with launchprogress.during(ctx, "Game", delay=30):
        ctx.emit(Event("step", "Game: launching game.exe"))
    assert desk.shown == [] and desk.closed == []


@pytest.mark.parametrize("where", ["has_terminal", "in_game_mode"])
def test_nothing_in_a_terminal_or_game_mode(desk, monkeypatch, where):
    monkeypatch.setattr(launchprogress.launchnotice, where, lambda: True)
    ctx = Context()
    before = ctx.emit
    with launchprogress.during(ctx, "Game", delay=0):
        assert ctx.emit == before
    assert desk.shown == []


@pytest.mark.parametrize(
    "line",
    ["Steam: launching app 5", "osu!: starting the game", "Starting Chaos Zero Nightmare…"],
)
def test_every_backends_start_line_ends_it(line):
    assert launchprogress.starts_game(Event("step", line))
    assert not launchprogress.starts_game(Event("log", line))
