# SPDX-License-Identifier: GPL-3.0-or-later
"""#2373: NTE opens its publisher launcher and waits for its Play.

Until the player presses Play only the launcher runs (no HTGame.exe). The launcher is not the
game, so NTE does not show as Playing (#1609, #1615), but ``nadare stop`` ends it and must say
so: it said "not running" and exited 1 while it ended the launcher.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import types
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare import app as nadare_app
from nadare.backends import winegame
from nadare.backends.direct import NteDirectBackend
from nadare.core.sources import nte


def _nte(tmp_path: Path) -> NteDirectBackend:
    values = {"install_dir": str(tmp_path / "nte"), "prefix": str(tmp_path / "prefix")}
    backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
    game = backend.install_dir() / nte.EXE
    game.parent.mkdir(parents=True, exist_ok=True)
    game.write_bytes(b"MZ")
    backend._write_version_file("1.5.8", "nte")
    backend._write_latest("1.5.8")
    return backend


@pytest.fixture(autouse=True)
def _quiet(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(winegame, "scan_pids", lambda query: [])


def _stop(monkeypatch, backend):
    stopped = []
    monkeypatch.setattr(backend, "stop", lambda: stopped.append(True))
    monkeypatch.setattr(nadare_app, "create_backend", lambda *a, **k: backend)
    args = types.SimpleNamespace(command="stop")
    rc = nadare_app._run_backend_command(args, None, "nte", None, lambda e: None)
    return rc, stopped


def test_the_launcher_alone_is_not_playing(tmp_path, monkeypatch):
    backend = _nte(tmp_path)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    status = backend.status()
    assert status.running is False
    assert status.state == "installed"


def test_stop_reports_the_open_launcher(tmp_path, monkeypatch, capsys):
    backend = _nte(tmp_path)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    rc, stopped = _stop(monkeypatch, backend)
    assert stopped == [True]
    assert rc == 0
    assert "nte: stopped" in capsys.readouterr().out


def test_stop_with_nothing_open_says_not_running(tmp_path, monkeypatch, capsys):
    backend = _nte(tmp_path)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    rc, _ = _stop(monkeypatch, backend)
    assert rc == 1
    assert "nte: not running" in capsys.readouterr().out


def test_the_launcher_window_is_found_by_its_own_exe(tmp_path):
    # NTEGlobalLauncher.exe only starts NTEGlobalGame.exe (the launcher window, not the game)
    # and is gone after that (NTE 1.5.12).
    from nadare.backends.wine import ProcessQuery, _query_matches

    backend = _nte(tmp_path)
    assert "NTEGlobalGame.exe" in backend.launcher_process_names
    query = ProcessQuery(
        prefix=str(backend.prefix()), names=backend.launcher_process_names, require_name=True
    )
    argv = [r"C:\Games\NevernessToEverness\NTEGlobal\NTEGlobalGame.exe", "/launcher", "/directly"]
    assert _query_matches(query, argv, {"WINEPREFIX": str(backend.prefix())})
