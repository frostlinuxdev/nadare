# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Stop reports a game that keeps running (#2588) and ends every helper it can see (#2590)."""

from __future__ import annotations

import signal
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context

from nadare import app
from nadare.backends import wine
from nadare.backends.czn import CznBackend, backend_parts
from nadare.backends.direct import NteDirectBackend
from nadare.core import process, runlock, sandbox
from nadare.core.backends import BackendError


def _backend(tmp_path, kind):
    cls = {"wine": wine.WineBackend, "nte": NteDirectBackend, "czn": CznBackend}[kind]
    name = {"wine": "wine", "nte": "direct-nte", "czn": "stove-czn"}[kind]
    profile = {"install_dir": str(tmp_path / "game"), "prefix": str(tmp_path / "prefix")}
    return cls(make_context(tmp_path, name, profile))


@pytest.mark.parametrize("kind", ["wine", "nte", "czn"])
def test_stop_fails_while_the_other_window_keeps_the_game_open(
    tmp_path, monkeypatch, capsys, kind
):
    backend = _backend(tmp_path, kind)
    prefix = backend._prefix() if kind == "wine" else backend.prefix()
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(wine, "STOP_ELSEWHERE_SECONDS", 0.3)
    monkeypatch.setattr(app, "create_backend", lambda *a, **kw: backend)
    monkeypatch.setattr(backend, "status", lambda: SimpleNamespace(running=True))
    args = SimpleNamespace(command="stop")
    with runlock.hold(prefix), pytest.raises(BackendError, match="still running"):
        app._run_backend_command(args, None, "game", None, None)
    assert "stopped" not in capsys.readouterr().out


def test_the_wait_is_longer_than_the_other_window_may_take():
    from nadare.backends.winegame_parts import launching

    assert launching.STOP_GRACE_SECONDS + 10 + 10 <= wine.STOP_ELSEWHERE_SECONDS


def test_czn_stop_passes_on_the_other_windows_answer(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "czn")
    monkeypatch.setattr(backend, "_stop_game_pids", lambda: [])
    monkeypatch.setattr(backend, "_running_elsewhere", lambda: True)
    monkeypatch.setattr(backend_parts.launching, "stop_elsewhere", lambda *a, **kw: True)
    assert backend.stop() is True


@pytest.mark.parametrize("pids", [[], [11]])
def test_czn_answers_the_window_that_asked(tmp_path, monkeypatch, pids):
    backend = _backend(tmp_path, "czn")
    monkeypatch.setattr(backend, "_stop_game_pids", lambda: pids)
    monkeypatch.setattr(backend, "_kill_game", lambda found=None: None)
    assert backend._stop_from_elsewhere() is bool(pids)
    assert backend.ctx.cancel.cancelled


@pytest.mark.parametrize("asked", ["stop", "_stop_from_elsewhere"])
def test_generic_wine_forces_a_helper_that_ignores_the_first_signal(tmp_path, monkeypatch, asked):
    backend = _backend(tmp_path, "wine")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(wine.time, "sleep", lambda _s: None)
    monkeypatch.setattr(wine, "stop_runner_wineserver", lambda **kw: None)
    alive, sent = {1, 2}, []

    def stop(pids, signal_=signal.SIGTERM):
        sent.append((list(pids), signal_))
        alive.difference_update({1} if signal_ == signal.SIGTERM else set(pids))

    monkeypatch.setattr(wine, "scan_pids", lambda _q: sorted(alive))
    monkeypatch.setattr(wine, "stop_pids", stop)
    getattr(backend, asked)()
    assert sent == [([1, 2], signal.SIGTERM), ([2], signal.SIGKILL)]
    assert not alive


def test_czn_never_signals_a_recycled_pid(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "czn")
    starts = {101: "old", 102: "same"}
    monkeypatch.setattr(process, "_pid_starttime", starts.get)
    monkeypatch.setattr(backend, "_game_pids", lambda helpers=True: [101, 102])
    monkeypatch.setattr(backend, "secure_mode_enabled", lambda: False)
    pids = backend._stop_game_pids()
    starts[101] = "another program"
    killed = []
    monkeypatch.setattr(wine.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    monkeypatch.setattr(backend, "_stop_game_pids", lambda: [])
    backend._kill_game(pids)
    assert killed == [102]
