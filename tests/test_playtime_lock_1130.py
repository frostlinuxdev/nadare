# SPDX-License-Identifier: GPL-3.0-or-later
"""The time played survives two writers (audit 11-30, P07 F5).

Play's heartbeat thread, the status probe and a second Nadare each loaded the playtime file,
changed it and saved it whole. A heartbeat that had loaded before Play's end saved the session
open again, so the end was lost. Each load-change-save now holds a lock (a thread lock and an
``flock`` beside the files, which another Nadare sees too).
"""

from __future__ import annotations

import fcntl
import threading
import time

import pytest

from nadare.core import playtime


def _lock_is_held() -> bool:
    path = playtime._lock_path()
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False


@pytest.mark.parametrize(
    "opened,act",
    [
        (False, lambda: playtime.start("wuwa", now=100.0)),
        (True, lambda: playtime.seen("wuwa", now=200.0)),
        (True, lambda: playtime.end("wuwa", now=300.0)),
        (True, lambda: playtime.recover(now=10_000.0)),
    ],
    ids=["start", "seen", "end", "recover"],
)
def test_every_save_happens_under_the_lock(monkeypatch, opened, act):
    if opened:
        playtime.start("wuwa", now=100.0)
    held = []
    real = playtime.atomicfile.write
    monkeypatch.setattr(
        playtime.atomicfile, "write", lambda *a, **k: held.append(_lock_is_held()) or real(*a, **k)
    )
    act()
    assert held and all(held)


def test_a_heartbeat_that_loaded_before_the_end_does_not_reopen_the_session(monkeypatch):
    playtime.start("wuwa", now=1000.0)
    real_load = playtime._load
    loaded, go = threading.Event(), threading.Event()

    def slow_load(name, **kwargs):
        data = real_load(name, **kwargs)
        if threading.current_thread().name == "beat" and not loaded.is_set():
            loaded.set()
            go.wait(2.0)  # the heartbeat has read the open session and is about to save it
        return data

    monkeypatch.setattr(playtime, "_load", slow_load)
    beat = threading.Thread(
        target=playtime.seen, args=("wuwa",), kwargs={"now": 1100.0}, name="beat"
    )
    beat.start()
    assert loaded.wait(2.0)
    ender = threading.Thread(target=playtime.end, args=("wuwa",), kwargs={"now": 1200.0})
    ender.start()
    time.sleep(0.3)
    go.set()
    beat.join(5)
    ender.join(5)

    last = playtime.sessions("wuwa")[-1]
    assert last["end"] == 1200.0  # Play's end stands
    assert playtime.total("wuwa", now=5000.0) == pytest.approx(200.0)


def test_without_flock_the_threads_of_one_nadare_still_take_turns(monkeypatch):
    """A file system without ``flock`` (some network mounts) still keeps Play's end."""

    def no_flock(*_a):
        raise OSError(38, "Function not implemented")

    monkeypatch.setattr(playtime.fcntl, "flock", no_flock)
    test_a_heartbeat_that_loaded_before_the_end_does_not_reopen_the_session(monkeypatch)
