# SPDX-License-Identifier: GPL-3.0-or-later
"""A Steam play session survives one empty process poll (audit 11-30, P10 F5).

The running loop ended the launch on the first poll that found none of the game's processes.
A two-stage launcher that restarts itself, or one failed host listing in the Flatpak, made that
gap: playtime stopped, the sleep inhibitor went, and the page offered Launch again while the
game still ran. The game now counts as ended only after a few empty polls in a row.
"""

from __future__ import annotations

from test_steam_launch_wait import _backend, _scripted, clock  # noqa: F401 - fixture

from nadare.backends import steam as steam_backend


def test_one_empty_poll_while_running_does_not_end_the_launch(tmp_path, monkeypatch, clock):  # noqa: F811
    events = []
    backend = _backend(tmp_path, events)
    monkeypatch.setattr(steam_backend, "stream", lambda *a, **k: 0)
    answers = [[42], [42], [], [43], [43], [], [], [], [], []]
    seen = _scripted(monkeypatch, backend, answers)
    assert backend.launch() == 0
    assert len(seen) >= 5  # it saw the second stage (43) after the gap


def test_the_game_ending_still_ends_the_launch_soon(tmp_path, monkeypatch, clock):  # noqa: F811
    events = []
    backend = _backend(tmp_path, events)
    monkeypatch.setattr(steam_backend, "stream", lambda *a, **k: 0)
    _scripted(monkeypatch, backend, [[42], [42], []])
    start = clock.now
    assert backend.launch() == 0
    assert clock.now - start <= 30  # a few polls of grace, not minutes
