# SPDX-License-Identifier: GPL-3.0-or-later
"""A folder name that is not UTF-8 (an old drive or archive) works like any other (#2675)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nadare.core import installlock, movelog, paths, runlock, runlog, steamgrid, steamtools

ODD = os.fsdecode(b"g\xff\xe9me")


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def test_a_run_log_line_never_raises(tmp_path):
    with runlog.RunLog("g", "launch", logs_dir=tmp_path) as log:
        log.write_line(f"exec: bash '/mnt/{ODD}/run.sh'")
        assert log.path is not None
        name = log.path
    assert "run.sh" in name.read_text(encoding="utf-8")


def test_a_move_log_takes_the_folder(tmp_path):
    log = tmp_path / "move.log"
    movelog.append(log, f"removed /mnt/{ODD}")
    assert "removed" in log.read_text(encoding="utf-8")


def test_the_locks_take_the_folder(tmp_path):
    folder = tmp_path / ODD
    folder.mkdir()
    assert runlock._lock_path(folder).parent == paths.state_dir() / "running"
    with installlock.hold(folder, error=RuntimeError, message="busy"):
        pass
    with steamtools.config_lock(folder / "config.vdf", lock_dir=tmp_path):
        pass
    assert steamgrid.shortcut_appid(f'"/mnt/{ODD}/x"', "Game")


def test_a_title_from_such_a_folder_still_gets_placeholder_colours():
    from nadare.gui import theme

    assert len(theme._seed_colors(ODD)) == 3


def test_ordinary_folders_keep_their_lock_names():
    import hashlib

    folder = Path("/mnt/spiele/雪崩")
    assert runlock._lock_path(folder).stem == hashlib.sha256(str(folder).encode()).hexdigest()[:32]
