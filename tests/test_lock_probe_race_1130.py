# SPDX-License-Identifier: GPL-3.0-or-later
"""A status probe must never make a real operation look busy (audit 11-30 P07 F3).

The probe in ``_lock_in_progress`` took the lock exclusively for an instant, and every
``acquire()`` is non-blocking, so an Install or Move that landed in that instant was refused
with "another Nadare window is busy" although nothing held the lock. Two probes at once could
also see each other and refuse a launch.
"""

from __future__ import annotations

import errno
import fcntl
import os
import time

import pytest

from nadare.core import process


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def test_acquire_rides_out_a_probe_holding_the_lock_for_an_instant(monkeypatch):
    process.OperationLock("g").acquire().release()  # the lock file exists, as after any run
    real = fcntl.flock
    calls = []

    def probe_in_the_way(fd, op):
        calls.append(op)
        if len(calls) == 1 and op & fcntl.LOCK_EX:
            raise OSError(errno.EWOULDBLOCK, "Resource temporarily unavailable")
        return real(fd, op)

    monkeypatch.setattr(process.fcntl, "flock", probe_in_the_way)
    lock = process.OperationLock("g").acquire()
    try:
        assert lock.held
    finally:
        lock.release()


def test_a_lock_really_held_is_still_refused_quickly():
    with process.OperationLock("g"):
        started = time.monotonic()
        with pytest.raises(process.ProfileLockError):
            process.OperationLock("g").acquire()
        assert time.monotonic() - started < 1.0
        assert process.operation_in_progress("g") is True


def test_two_probes_at_once_do_not_see_each_other():
    process.OperationLock("g").acquire().release()
    other = os.open(process.OperationLock("g").path, os.O_RDWR)
    try:
        fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)  # another probe, mid-check
        assert process.operation_in_progress("g") is False
        assert process.launch_blocked("g") is False
    finally:
        os.close(other)


def test_a_probe_never_holds_the_lock_exclusively(monkeypatch):
    process.OperationLock("g").acquire().release()
    real = fcntl.flock
    ops = []
    monkeypatch.setattr(process.fcntl, "flock", lambda fd, op: ops.append(op) or real(fd, op))
    process.operation_in_progress("g")
    assert ops and not any(op & fcntl.LOCK_EX for op in ops)


def test_a_symlink_at_the_lock_path_is_never_followed(tmp_path):
    """acquire() truncated whatever a planted lock symlink pointed at (audit 11-30 P07 F8)."""
    victim = tmp_path / "precious.txt"
    victim.write_text("keep me")
    lock = process.OperationLock("g")
    lock.path.parent.mkdir(parents=True, exist_ok=True)
    lock.path.symlink_to(victim)
    with pytest.raises(process.ProfileLockError):
        lock.acquire()
    assert victim.read_text() == "keep me"
    assert process.operation_in_progress("g") is False
