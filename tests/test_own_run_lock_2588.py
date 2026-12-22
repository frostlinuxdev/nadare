# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A launch never takes its own run lock for another Nadare window (#2588)."""

from __future__ import annotations

import time

import pytest
from _backend_helpers import make_context

from nadare.backends import wine
from nadare.backends.czn import CznBackend
from nadare.backends.direct import NteDirectBackend
from nadare.core import runlock, sandbox

KINDS = {
    "wine": (wine.WineBackend, "wine"),
    "nte": (NteDirectBackend, "direct-nte"),
    "czn": (CznBackend, "stove-czn"),
}


@pytest.fixture(params=sorted(KINDS))
def make(request, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(wine, "stop_runner_wineserver", lambda **kw: None)
    cls, name = KINDS[request.param]
    profile = {"install_dir": str(tmp_path / "game"), "prefix": str(tmp_path / "prefix")}
    return lambda: cls(make_context(tmp_path, name, dict(profile)))


def test_stop_inside_a_launch_does_not_wait_for_its_own_lock(make):
    backend = make()
    started = time.monotonic()
    with backend._run_lock():
        assert backend._running_elsewhere() is False
        backend.stop()
    assert time.monotonic() - started < 5


def test_another_window_still_sees_the_launch(make):
    launching, other = make(), make()
    with launching._run_lock():
        assert other._running_elsewhere() is True
    assert other._running_elsewhere() is False


def test_the_mark_ends_with_the_launch(make):
    backend = make()
    with pytest.raises(RuntimeError), backend._run_lock():
        raise RuntimeError
    prefix = backend._prefix() if hasattr(backend, "_prefix") else backend.prefix()
    with runlock.hold(prefix):
        assert backend._running_elsewhere() is True


def test_a_launch_removes_the_session_a_crash_left(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    backend = CznBackend(make_context(tmp_path, "stove-czn", {"prefix": str(tmp_path / "prefix")}))
    stale = backend._session()
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("{}")
    with backend._run_lock():
        backend._cleanup_stale_session()
    assert not stale.exists()
