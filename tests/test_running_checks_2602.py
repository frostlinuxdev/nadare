# SPDX-License-Identifier: GPL-3.0-or-later
"""#2602: every step that touches a game's files looks for the game itself, under its lock."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context
from _gui_settle import settle
from test_1293_settings_location import (  # noqa: F401 - fixture reuse
    _catalog,
    _load,
    _saved,
    _settle,
    qapp,
    rig,
)

from nadare.backends import direct_strinova
from nadare.backends import winegame as wg
from nadare.backends.czn import CznBackend
from nadare.backends.czn.backend_parts import launching
from nadare.backends.launcher_parts import nikke_backend
from nadare.core import process, runlock
from nadare.core.backends import BackendError
from nadare.gui.main_window_parts.confirm import ConfirmMixin


def test_the_prefix_is_not_rebuilt_under_a_running_game(tmp_path, monkeypatch):
    game = direct_strinova.StrinovaBackend(
        make_context(tmp_path, "direct-strinova", {"prefix": str(tmp_path / "prefix")})
    )
    (tmp_path / "prefix" / "drive_c").mkdir(parents=True)
    monkeypatch.setattr(wg, "scan_pids", lambda patterns: [])  # no launcher
    monkeypatch.setattr(game, "_running_elsewhere", lambda: False)
    monkeypatch.setattr(game, "_game_running", lambda: True)
    with pytest.raises(BackendError, match="Stop the game"):
        game.remake_prefix()
    assert (tmp_path / "prefix" / "drive_c").is_dir()


def test_change_location_waits_for_another_windows_install(rig, qapp):  # noqa: F811
    _catalog(rig, rig.tmp / "gone" / "Nadare" / "Brown Dust 2")
    (rig.tmp / "Big").mkdir()
    rig.picks.append(rig.tmp / "Big")
    _load(rig, qapp)
    before = _saved(rig)
    lock = process.OperationLock("bd2")
    lock.acquire()
    try:
        rig.page.change_location_button.click()
        settle()
        _settle(qapp)
        assert _saved(rig) == before
    finally:
        lock.release()
    rig.picks.append(rig.tmp / "Big")
    rig.page.change_location_button.click()
    settle()
    _settle(qapp)
    assert _saved(rig) != before
    assert not process.operation_in_progress("bd2")


@pytest.mark.parametrize("busy, notice, started", [
    (False, True, True), (True, True, False), (False, False, False),
])
def test_rebuild_asks_what_the_other_operations_ask(busy, notice, started):
    calls = []
    window = SimpleNamespace(
        config=SimpleNamespace(profiles={"g": {}}),
        predownloads=SimpleNamespace(is_busy=lambda profile: busy),
        _show_predownload_error=lambda *a: calls.append("busy"),
        _confirm_remake_prefix=lambda profile: True,
        _confirm_action=lambda profile, operation: notice and operation == "remake_prefix",
        open_game=lambda profile: None,
        _start=lambda *a: calls.append(a),
    )
    ConfirmMixin._on_remake_prefix_requested(window, "g")
    assert (("g", "remake_prefix") in calls) is started
    assert ("busy" in calls) is busy


@pytest.mark.parametrize("late", ["elsewhere", "here", None])
def test_nikke_looks_again_once_it_has_the_lock(tmp_path, monkeypatch, late):
    game = nikke_backend.NikkeBackend(
        make_context(tmp_path, "launcher-nikke", {"prefix": str(tmp_path / "prefix")})
    )

    def started(where):
        return late == where and process.operation_in_progress(game.ctx.name)

    updated = []
    monkeypatch.setattr(game, "_running_elsewhere", lambda: started("elsewhere"))
    monkeypatch.setattr(
        nikke_backend._launcher, "scan_pids", lambda query: [7] if started("here") else []
    )
    monkeypatch.setattr(game, "_update_before_play_locked", lambda: updated.append(1))
    game._update_before_play()
    assert updated == ([] if late else [1])
    assert not process.operation_in_progress(game.ctx.name)


def test_a_left_over_crash_handler_does_not_hide_the_game_elsewhere(tmp_path, monkeypatch):
    game = CznBackend(make_context(tmp_path, "stove-czn", {"prefix": str(tmp_path / "prefix")}))
    monkeypatch.setattr(game, "_game_pids", lambda *, helpers=True: [7] if helpers else [])
    monkeypatch.setattr(game, "_running_elsewhere", lambda: True)
    monkeypatch.setattr(game, "_kill_game", lambda pids: pytest.fail("stopped the wrong process"))
    asked = []
    monkeypatch.setattr(
        launching, "stop_elsewhere", lambda prefix, info: asked.append(prefix) or True
    )
    assert game.stop() is True
    assert asked == [game.prefix()]


def test_a_second_stop_is_heard_after_the_game_ignored_the_first(tmp_path):
    prefix = tmp_path / "prefix"
    answers = iter([False, OSError("no such process"), True])
    calls = []

    def on_stop():
        answer = next(answers)
        calls.append(answer)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def wait(request):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            reply = runlock.stop_reply(prefix, request)
            if reply is not None:
                return reply
            time.sleep(0.05)
        return None

    with runlock.guard(prefix, on_stop):
        replies = [wait(runlock.request_stop(prefix)) for _ in range(3)]
        time.sleep(0.5)  # an answered request is not run again
    assert replies == [False, False, True]
    assert len(calls) == 3
