# SPDX-License-Identifier: GPL-3.0-or-later
"""#1952: how long each game was played, one session per play, kept in seconds.

The GUI sees a game start and stop through its status probes (every 30 s, external starts
included). Each probe that sees it running is a heartbeat; a session the app never saw end
(Nadare was killed, the machine lost power) is closed at its last heartbeat the next time.
"""

from __future__ import annotations

import json

import pytest

from nadare.core import paths, playtime


def _file(name: str = "wuwa"):
    return paths.state_dir() / "playtime" / f"{name}.json"


def _heartbeats(start: float, last: float, name: str = "wuwa") -> None:
    """A session opened at ``start`` and seen every 30 s (as the status probe does) to ``last``."""
    playtime.start(name, now=start)
    now = start
    while now < last:
        now = min(last, now + 30.0)
        playtime.seen(name, now=now)


def test_a_session_counts_from_start_to_end() -> None:
    playtime.start("wuwa", now=1000.0)
    playtime.seen("wuwa", now=1090.0)
    playtime.end("wuwa", now=1125.5)

    assert playtime.total("wuwa", now=5000.0) == pytest.approx(125.5)
    [session] = playtime.sessions("wuwa")
    assert session["start"] == 1000.0
    assert session["end"] == 1125.5
    assert session["status"] == "ended"


def test_sessions_add_up_and_seconds_are_kept() -> None:
    for start in (0.0, 10_000.0):
        playtime.start("wuwa", now=start)
        playtime.end("wuwa", now=start + 59.0)

    assert playtime.total("wuwa") == pytest.approx(118.0)  # never floored to minutes


def test_an_open_session_counts_up_to_now() -> None:
    _heartbeats(1000.0, 1270.0)

    assert playtime.total("wuwa", now=1300.0) == pytest.approx(300.0)


def test_starting_twice_keeps_one_session() -> None:
    playtime.start("wuwa", now=1000.0)
    playtime.start("wuwa", now=1030.0)
    playtime.end("wuwa", now=1100.0)

    assert len(playtime.sessions("wuwa")) == 1
    assert playtime.total("wuwa") == pytest.approx(100.0)


def test_end_without_a_session_is_harmless() -> None:
    playtime.end("wuwa", now=1000.0)

    assert playtime.total("wuwa") == 0.0
    assert playtime.sessions("wuwa") == []


def test_a_session_nobody_saw_end_closes_at_its_last_heartbeat() -> None:
    _heartbeats(1000.0, 1600.0)

    closed = playtime.recover(now=90_000.0)

    assert closed == ["wuwa"]
    [session] = playtime.sessions("wuwa")
    assert session["end"] == 1600.0
    assert session["status"] == "recovered"
    assert playtime.total("wuwa", now=99_999.0) == pytest.approx(600.0)


def test_a_fresh_session_is_not_recovered() -> None:
    playtime.start("wuwa", now=1000.0)

    assert playtime.recover(now=1030.0) == []
    assert playtime.sessions("wuwa")[0]["end"] is None


def test_the_end_can_say_the_game_crashed() -> None:
    playtime.start("wuwa", now=1000.0)
    playtime.end("wuwa", now=1004.0, status="crashed")

    assert playtime.sessions("wuwa")[0]["status"] == "crashed"


def test_old_sessions_are_trimmed_but_the_total_stays() -> None:
    for i in range(playtime.MAX_SESSIONS + 5):
        playtime.start("wuwa", now=i * 100.0)
        playtime.end("wuwa", now=i * 100.0 + 10.0)

    assert len(playtime.sessions("wuwa")) == playtime.MAX_SESSIONS
    assert playtime.total("wuwa") == pytest.approx((playtime.MAX_SESSIONS + 5) * 10.0)


@pytest.mark.parametrize(
    "content", ["", "not json", "[]", '{"total": "lots", "sessions": {}}', '{"sessions": [5]}']
)
def test_a_damaged_file_never_breaks_the_launch(content: str) -> None:
    _file().parent.mkdir(parents=True, exist_ok=True)
    _file().write_text(content)

    assert playtime.total("wuwa") == 0.0
    playtime.start("wuwa", now=1000.0)
    playtime.end("wuwa", now=1010.0)
    assert playtime.total("wuwa") == pytest.approx(10.0)


def test_a_profile_name_cannot_reach_outside_the_folder() -> None:
    with pytest.raises(ValueError):
        playtime.start("../escape", now=1.0)
    assert not (paths.state_dir() / "escape.json").exists()


def test_the_file_is_plain_json_in_the_state_dir() -> None:
    playtime.start("wuwa", now=1000.0)
    playtime.end("wuwa", now=1010.0)

    data = json.loads(_file().read_text())
    assert data["total"] == pytest.approx(10.0)


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, ""),
        (59, "under a minute"),
        (60, "1 min"),
        (59 * 60 + 59, "59 min"),
        (3600, "1 h"),
        (3600 + 12 * 60 + 30, "1 h 12 min"),
        (250 * 3600, "250 h"),
    ],
)
def test_the_time_played_reads_as_hours_and_minutes(seconds: float, text: str) -> None:
    assert playtime.human(seconds) == text


# ---- what the status probes feed in -------------------------------------------------------
def test_observe_follows_the_running_transitions() -> None:
    playtime.observe("wuwa", was_running=False, running=True, now=1000.0)
    playtime.observe("wuwa", was_running=True, running=True, now=1030.0)
    playtime.observe("wuwa", was_running=True, running=True, now=1060.0)
    playtime.observe("wuwa", was_running=True, running=False, now=1090.0)
    playtime.observe("wuwa", was_running=False, running=False, now=2000.0)

    [session] = playtime.sessions("wuwa")
    assert (session["start"], session["end"]) == (1000.0, 1090.0)
    assert playtime.total("wuwa", now=9999.0) == pytest.approx(90.0)


def test_a_stale_session_ends_at_its_last_heartbeat_when_the_game_starts_again() -> None:
    """Nadare was killed while the game ran: the next start must not count the gap."""
    _heartbeats(1000.0, 1300.0)

    playtime.observe("wuwa", was_running=False, running=True, now=50_000.0)
    playtime.observe("wuwa", was_running=True, running=False, now=50_060.0)

    first, second = playtime.sessions("wuwa")
    assert (first["end"], first["status"]) == (1300.0, "recovered")
    assert (second["start"], second["end"]) == (50_000.0, 50_060.0)
    assert playtime.total("wuwa") == pytest.approx(360.0)


def test_a_stale_open_session_never_counts_past_its_last_heartbeat() -> None:
    _heartbeats(1000.0, 1300.0)

    assert playtime.total("wuwa", now=90_000.0) == pytest.approx(300.0)


def test_observe_never_raises(monkeypatch) -> None:
    def broken(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr(playtime, "_load", broken)

    playtime.observe("wuwa", was_running=False, running=True)  # logged, not raised
    playtime.observe("../bad", was_running=False, running=True)


# ---- the game page says it ------------------------------------------------------------------
@pytest.fixture
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_the_game_page_shows_the_time_played_next_to_the_version(qapp) -> None:
    from nadare.core.backends import Status
    from nadare.gui.game_view import GameView

    _file("sample").parent.mkdir(parents=True, exist_ok=True)
    _file("sample").write_text(json.dumps({"total": 3 * 3600 + 5 * 60 + 20, "sessions": []}))
    view = GameView()
    try:
        view.set_profile("sample", {"title": "Sample"})
        view.set_status(Status("installed", version="1.0.0"))
        assert view.version_label.text() == "v1.0.0 · 3 h 5 min played"
    finally:
        view.deleteLater()


def test_a_game_never_played_shows_no_time(qapp) -> None:
    from nadare.core.backends import Status
    from nadare.gui.game_view import GameView

    view = GameView()
    try:
        view.set_profile("fresh", {"title": "Fresh"})
        view.set_status(Status("installed", version="1.0.0"))
        assert view.version_label.text() == "v1.0.0"
    finally:
        view.deleteLater()


# ---- Play records the session itself ------------------------------------------------------
# The status probe only covers the game on screen, skips a game that is busy (a launch is) and
# stops while the window is hidden, so Play keeps its own heartbeat while the game runs.
class _Game:
    def __init__(self, fn, name: str = "wuwa") -> None:
        from types import SimpleNamespace

        self._fn = fn
        self.ctx = SimpleNamespace(name=name, profile={}, config=None)

    def launch(self):
        return self._fn()


@pytest.fixture
def gate(monkeypatch):
    from nadare.core import launchgate

    monkeypatch.setattr(launchgate, "check", lambda _b, **_k: None)
    monkeypatch.setattr(launchgate, "_inhibit_enabled", lambda _b: False)
    monkeypatch.setattr(playtime, "HEARTBEAT_SECONDS", 0.02)
    monkeypatch.setattr(playtime, "_HEARTBEAT_WRITE_SECONDS", 0.0)
    return launchgate


def test_play_records_a_session_with_heartbeats(gate) -> None:
    import time

    seen: list[float] = []

    def game():
        time.sleep(0.2)
        seen.append(playtime.sessions("wuwa")[-1]["last_seen"])
        return 0

    assert gate.play(_Game(game)) == 0

    [session] = playtime.sessions("wuwa")
    assert session["status"] == "ended"
    assert seen[0] > session["start"]  # the heartbeat ran while the game did
    assert 0.15 < playtime.total("wuwa") < 5


def test_a_crash_is_recorded_as_one(gate) -> None:
    assert gate.play(_Game(lambda: -11)) == -11

    assert playtime.sessions("wuwa")[-1]["status"] == "crashed"


def test_a_launch_that_raises_closes_its_session(gate) -> None:
    def boom():
        raise RuntimeError("runner gone")

    with pytest.raises(RuntimeError):
        gate.play(_Game(boom))

    assert playtime.sessions("wuwa")[-1]["status"] == "failed"
    assert playtime.sessions("wuwa")[-1]["end"] is not None


def test_a_refused_check_records_nothing(gate, monkeypatch) -> None:
    from nadare.core.backends import BackendError

    def refuse(_b, **_k):
        raise BackendError("held")

    monkeypatch.setattr(gate, "check", refuse)
    with pytest.raises(BackendError):
        gate.play(_Game(lambda: 0))

    assert playtime.sessions("wuwa") == []


def test_a_broken_store_never_stops_the_game(gate, monkeypatch) -> None:
    def broken(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr(playtime, "_load", broken)

    assert gate.play(_Game(lambda: 0)) == 0
