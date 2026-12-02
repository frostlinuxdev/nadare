# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Flatpak: a second Play of a game already running in another window must not hang (audit 11-30).

The run lock was taken with a blocking flock: a desktop shortcut or ``nadare launch`` started
while the game ran in another ``flatpak run`` waited in the kernel for the whole session, with
no message, no Stop, the sleep inhibitor held and play time counting.
"""

from __future__ import annotations

import threading
import time

import pytest
from test_flatpak_running_elsewhere import _backend, _end, _holder

from nadare.backends import winegame as wg
from nadare.core import runlock, sandbox
from nadare.core.backends import BackendError
from nadare.core.events import Cancel, Cancelled


def test_a_held_lock_is_refused_after_a_short_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(runlock, "BUSY_WAIT", 0.5)
    prefix = tmp_path / "prefix"
    proc = _holder(prefix, tmp_path)
    try:
        started = time.monotonic()
        with pytest.raises(runlock.Busy), runlock.hold(prefix):
            pass
        assert time.monotonic() - started < 5
    finally:
        _end(proc)


def test_a_lock_released_during_the_wait_is_taken(tmp_path, monkeypatch):
    """Play right after Stop: the stopping window lets go a moment later; that is not busy."""
    monkeypatch.setattr(runlock, "BUSY_WAIT", 10.0)
    prefix = tmp_path / "prefix"
    proc = _holder(prefix, tmp_path)
    threading.Timer(0.5, _end, args=(proc,)).start()
    started = time.monotonic()
    taken = []
    with runlock.hold(prefix):
        taken.append(time.monotonic() - started)
    proc.wait(timeout=10)
    assert 0.3 < taken[0] < 5


def test_the_wait_obeys_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr(runlock, "BUSY_WAIT", 60.0)
    prefix = tmp_path / "prefix"
    cancel = Cancel()
    proc = _holder(prefix, tmp_path)
    try:
        threading.Timer(0.3, cancel.cancel).start()
        started = time.monotonic()
        with pytest.raises(Cancelled), runlock.hold(prefix, cancel=cancel):
            pass
        assert time.monotonic() - started < 5
    finally:
        _end(proc)


def test_in_flatpak_a_second_play_says_the_game_is_running(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(runlock, "BUSY_WAIT", 0.5)
    backend = _backend(tmp_path)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda strict=False: None)
    started_game = []
    monkeypatch.setattr(wg, "stream", lambda *a, **k: started_game.append(a) or 0)
    proc = _holder(backend.prefix(), tmp_path)
    try:
        started = time.monotonic()
        with pytest.raises(BackendError, match="already running in another Nadare window"):
            backend.launch()
        assert time.monotonic() - started < 5
    finally:
        _end(proc)
    assert started_game == []


def test_in_flatpak_stop_ends_the_wait_for_another_window(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(runlock, "BUSY_WAIT", 60.0)
    backend = _backend(tmp_path)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda strict=False: None)
    monkeypatch.setattr(wg, "stream", lambda *a, **k: 0)
    proc = _holder(backend.prefix(), tmp_path)
    try:
        threading.Timer(0.3, backend.ctx.cancel.cancel).start()
        started = time.monotonic()
        with pytest.raises(Cancelled):
            backend.launch()
        assert time.monotonic() - started < 5
    finally:
        _end(proc)
