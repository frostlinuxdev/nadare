# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The end of the program and the tasks still on Qt's global thread pool (#1062).

At the end PyQt deletes the objects Python owns. A pool task that is still running then emits
on a deleted object, which is a segmentation fault, so the window's exit waits for the pool
first. Moving or deleting a game's files is always waited for. Fetching a picture is not worth
that: such a task is marked :func:`droppable`, and is left behind after a grace period.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from PyQt6.QtCore import QThreadPool

_lock = threading.Lock()
_droppable = 0
_exiting = False

_POLL_MS = 50


def exiting() -> bool:
    """``True`` once the window is gone: a picture still in the queue is not needed any more."""
    return _exiting


@contextmanager
def droppable() -> Iterator[None]:
    """Mark the pool task running this as one the exit need not wait for."""
    global _droppable
    with _lock:
        _droppable += 1
    try:
        yield
    finally:
        with _lock:
            _droppable -= 1


def wait_for_exit(grace_ms: int = 5000) -> bool:
    """Wait for the pool; ``False`` when only droppable tasks still run after ``grace_ms``.

    After ``False`` the caller must end the process without Python's own clean-up.
    """
    global _exiting
    pool = QThreadPool.globalInstance()
    if pool is None:
        return True
    limit = pool.maxThreadCount()
    deadline = time.monotonic() + grace_ms / 1000
    _exiting = True
    try:
        while not pool.waitForDone(_POLL_MS):
            active = pool.activeThreadCount()
            if active >= pool.maxThreadCount():
                # Downloads may take every thread: let what is still queued start.
                pool.setMaxThreadCount(active + 4)
                continue
            with _lock:
                left_behind = _droppable
            if time.monotonic() >= deadline and active <= left_behind:
                return False
        return True
    finally:
        _exiting = False
        pool.setMaxThreadCount(limit)


__all__ = ["droppable", "exiting", "wait_for_exit"]
