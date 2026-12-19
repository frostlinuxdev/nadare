# SPDX-License-Identifier: GPL-3.0-or-later
"""Endfield launch diagnostics compare storage metadata without logging names or data."""

import os

import pytest
from _backend_helpers import make_context

from nadare.backends.direct import DirectBackend, EndfieldBackend
from nadare.core import sandbox
from nadare.core.backends import BackendError


@pytest.fixture
def play(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    game = tmp_path / "game"
    game.mkdir()
    ctx = make_context(tmp_path, "direct-endfield", {
        "prefix": str(prefix), "install_dir": str(game), "secure_mode": True,
    })
    backend = EndfieldBackend(ctx)
    lines = []
    monkeypatch.setattr(backend, "info", lines.append)
    monkeypatch.setenv("NADARE_ENDFIELD_DIAGNOSTICS", "1")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    return backend, prefix, game, lines


@pytest.mark.parametrize("layout", ["separate", "shared", "plain"])
def test_play_reports_changed_areas_without_names_or_contents(play, monkeypatch, layout):
    backend, prefix, game, lines = play
    root = prefix
    if layout == "separate":
        root = prefix / "pfx"
        root.mkdir()
    elif layout == "shared":
        (prefix / "pfx").symlink_to(".")
    drive = root / "drive_c"
    app = drive / "users" / "private-user" / "AppData" / "LocalLow" / "vendor"
    app.mkdir(parents=True)
    other = drive / "users" / "other" / "AppData" / "Roaming"
    other.mkdir(parents=True)
    data = drive / "ProgramData"
    data.mkdir()
    existing = app / "private-file"
    existing.write_bytes(b"private-content")
    registry = root / "user.reg"
    registry.write_bytes(b"before")
    os.utime(registry, ns=(1234567890, 1234567890))
    stamp = registry.stat().st_mtime_ns

    def launch(self):
        self._launch_started = object()
        os.utime(existing, ns=(1, 1))
        (data / "private-name").write_bytes(b"private-content")
        (other / "private-file").touch()
        (game / "private-game").touch()
        registry.unlink()
        return 17

    monkeypatch.setattr(DirectBackend, "launch", launch)
    assert backend.launch() == 17
    log = "\n".join(lines)
    assert "package=flatpak" in log and f"layout={layout}" in log
    assert "LocalLow=1" in log and "Roaming=1" in log
    assert "ProgramData=1" in log and "install=1" in log
    assert "user.reg=1" in log and "system.reg=0" in log
    assert f"user.reg=1@{stamp}->0@0" in log
    assert "private-" not in log and str(prefix) not in log


def test_diagnostics_ignore_linked_folders_and_survive_an_aborted_game(play, monkeypatch):
    backend, prefix, game, lines = play
    drive = prefix / "drive_c"
    drive.mkdir()
    (drive / "ProgramData").symlink_to(game, target_is_directory=True)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)

    def launch(self):
        self._launch_started = object()
        (game / "change").touch()
        raise BackendError("game exited")

    monkeypatch.setattr(DirectBackend, "launch", launch)
    with pytest.raises(BackendError, match="game exited"):
        backend.launch()
    log = "\n".join(lines)
    assert "package=host" in log and "ProgramData=0" in log and "install=1" in log


def test_no_comparison_for_refused_or_unrequested_launch(play, monkeypatch):
    from nadare.core import endfield_storage

    backend, prefix, game, lines = play
    monkeypatch.setattr(DirectBackend, "launch", lambda self: 1)
    backend.launch()
    assert not any("ProgramData=" in line for line in lines)
    monkeypatch.delenv("NADARE_ENDFIELD_DIAGNOSTICS")
    monkeypatch.setattr(endfield_storage, "snapshot", lambda *a: pytest.fail("unexpected scan"))

    def launch(self):
        self._launch_started = object()
        return 0

    monkeypatch.setattr(DirectBackend, "launch", launch)
    assert backend.launch() == 0
    assert not any("ProgramData=" in line for line in lines)


def test_unreadable_tree_reports_incomplete_scan_without_interrupting_play(play, monkeypatch):
    backend, prefix, game, lines = play
    scan = os.scandir

    def unreadable(path):
        if path == game:
            raise PermissionError("private-path")
        return scan(path)

    def launch(self):
        self._launch_started = object()
        return 0

    monkeypatch.setattr(os, "scandir", unreadable)
    monkeypatch.setattr(DirectBackend, "launch", launch)
    assert backend.launch() == 0
    log = "\n".join(lines)
    assert "partial" in log and "private-path" not in log


def test_truncated_scan_is_flagged(play, monkeypatch):
    from nadare.core import endfield_storage

    backend, prefix, game, lines = play
    monkeypatch.setattr(endfield_storage, "_MAX_ENTRIES", 1)

    def launch(self):
        self._launch_started = object()
        return 0

    monkeypatch.setattr(DirectBackend, "launch", launch)
    assert backend.launch() == 0
    assert "partial" in "\n".join(lines)
