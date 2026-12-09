# SPDX-License-Identifier: GPL-3.0-or-later
"""A direct game's launch says when files of its last finished sync are gone (#2281 item 9).

Only missing files: a translation patch or the game's own in-game update changes sizes on
purpose, so a size difference is not reported. The check reads the local record only (no
network) and never blocks the launch.
"""

from __future__ import annotations

import json

from _backend_helpers import make_context

from nadare.backends.direct_bpsr import BpsrBackend
from nadare.core import installedfiles
from nadare.core.events import Event


def _backend(tmp_path, files):
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    ctx = make_context(tmp_path, "direct-bpsr", {"install_dir": str(game_dir)})
    events: list[Event] = []
    ctx.emit = events.append
    backend = BpsrBackend(ctx)
    record = installedfiles.record_path(backend.install_dir())
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "game": backend._installed_tag(),
                "version": "1.0",
                "files": {p: {"size": 4, "md5": "0" * 32} for p in files},
            }
        )
    )
    return backend, events


def test_nothing_is_said_when_every_recorded_file_is_there(tmp_path):
    backend, events = _backend(tmp_path, ["a.pak", "sub/b.pak"])
    (backend.install_dir() / "a.pak").write_bytes(b"1234")
    (backend.install_dir() / "sub").mkdir()
    (backend.install_dir() / "sub/b.pak").write_bytes(b"123456789")  # size differs: fine
    assert backend._note_missing_files() == []
    assert not events


def test_missing_files_are_named_once_with_the_fix(tmp_path):
    backend, events = _backend(tmp_path, ["a.pak", "sub/b.pak", "c.pak"])
    (backend.install_dir() / "a.pak").write_bytes(b"1234")
    assert backend._note_missing_files() == ["c.pak", "sub/b.pak"]
    status = [e.message for e in events if e.kind == "status"]
    assert len(status) == 1
    assert "2 game files are missing" in status[0]
    assert "c.pak" in status[0]
    assert "Check game files" in status[0]
    assert [e for e in events if e.kind == "log"]


def test_no_record_says_nothing(tmp_path):
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    ctx = make_context(tmp_path, "direct-bpsr", {"install_dir": str(game_dir)})
    events: list[Event] = []
    ctx.emit = events.append
    assert BpsrBackend(ctx)._note_missing_files() == []
    assert not events


def test_a_dangling_symlink_counts_as_missing_but_a_link_to_a_file_does_not(tmp_path):
    backend, _events = _backend(tmp_path, ["a.pak", "b.pak"])
    target = tmp_path / "real.pak"
    target.write_bytes(b"1234")
    (backend.install_dir() / "a.pak").symlink_to(target)
    (backend.install_dir() / "b.pak").symlink_to(tmp_path / "gone.pak")
    assert backend._note_missing_files() == ["b.pak"]


def test_launch_runs_the_check_and_still_launches(tmp_path, monkeypatch):
    backend, _events = _backend(tmp_path, ["missing.pak"])
    exe = backend.install_dir() / "Game.exe"
    exe.write_bytes(b"MZ")
    calls = []
    monkeypatch.setattr(backend, "direct_target", lambda: exe)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda strict: None)
    monkeypatch.setattr(backend, "_ensure_sign_in_runtime", lambda: None)
    monkeypatch.setattr(backend, "_ensure_game_drive", lambda: None)
    monkeypatch.setattr(backend, "_note_missing_files", lambda: calls.append("check") or [])
    monkeypatch.setattr(backend, "_launch_direct", lambda: calls.append("launch") or 0)
    assert backend.launch() == 0
    assert calls == ["check", "launch"]


def test_one_missing_file_reads_as_one(tmp_path):
    backend, events = _backend(tmp_path, ["only.pak"])
    backend._note_missing_files()
    status = [e.message for e in events if e.kind == "status"]
    assert "1 game file is missing (only.pak)" in status[0]
