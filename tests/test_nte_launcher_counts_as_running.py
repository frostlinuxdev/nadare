# SPDX-License-Identifier: GPL-3.0-or-later
"""#2373: NTE opens its publisher launcher and waits for its Play.

Until the player presses Play only the launcher runs (no HTGame.exe), and the game page and
``nadare stop`` must still see NTE as running: else the page offers Play a second time and
``stop`` says "not running" while it ends the launcher.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import winegame
from nadare.backends.direct import NteDirectBackend
from nadare.backends.direct_tof import TofBackend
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


def test_the_launcher_alone_counts_as_running(tmp_path, monkeypatch):
    backend = _nte(tmp_path)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    status = backend.status()
    assert status.running is True
    assert status.state == "running"


def test_without_the_launcher_or_the_game_it_is_not_running(tmp_path, monkeypatch):
    backend = _nte(tmp_path)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    status = backend.status()
    assert status.running is False
    assert status.state == "installed"


def test_only_games_that_opt_in_count_their_launcher():
    assert NteDirectBackend.launcher_counts_as_running is True
    assert TofBackend.launcher_counts_as_running is False
