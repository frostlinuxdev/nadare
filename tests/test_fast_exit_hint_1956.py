# SPDX-License-Identifier: GPL-3.0-or-later
"""A game that closes in its first seconds and writes a known file gets a hint (#1956).

"It closes" says little. Some games leave a file that names the cause when they die at start
(Genshin Impact writes driverError.log on a graphics driver error). A small per-game table ties
such a file to a short run, and the page then says what to try. The file is only looked at, never
deleted: a run counts when the file is new or newer than before the launch.
"""

from __future__ import annotations

import os
import time

from _backend_helpers import make_context

from nadare.backends import direct
from nadare.core import fastexit
from nadare.core.runtimewatch import RuntimeWatch

LOG = fastexit.Artifact("driverError.log", 20, "try another runner")


def _touch(path, when):
    path.write_text("x")
    os.utime(path, (when, when))


# ---- the table check ---------------------------------------------------------------------------
def test_a_new_file_after_a_short_run_gives_the_hint(tmp_path):
    before = fastexit.snapshot(tmp_path, (LOG,))
    (tmp_path / "driverError.log").write_text("driver error")
    assert fastexit.hints(tmp_path, (LOG,), before, ran=5) == ["try another runner"]


def test_a_rewritten_file_counts(tmp_path):
    _touch(tmp_path / "driverError.log", time.time() - 3600)
    before = fastexit.snapshot(tmp_path, (LOG,))
    _touch(tmp_path / "driverError.log", time.time())
    assert fastexit.hints(tmp_path, (LOG,), before, ran=5) == ["try another runner"]


def test_an_old_file_left_from_an_earlier_run_does_not_count(tmp_path):
    _touch(tmp_path / "driverError.log", time.time() - 3600)
    before = fastexit.snapshot(tmp_path, (LOG,))
    assert fastexit.hints(tmp_path, (LOG,), before, ran=5) == []


def test_a_long_run_does_not_count(tmp_path):
    before = fastexit.snapshot(tmp_path, (LOG,))
    (tmp_path / "driverError.log").write_text("driver error")
    assert fastexit.hints(tmp_path, (LOG,), before, ran=25) == []


def test_no_file_no_hint(tmp_path):
    before = fastexit.snapshot(tmp_path, (LOG,))
    assert fastexit.hints(tmp_path, (LOG,), before, ran=1) == []


def test_the_file_is_never_deleted(tmp_path):
    _touch(tmp_path / "driverError.log", time.time() - 3600)
    fastexit.snapshot(tmp_path, (LOG,))
    assert (tmp_path / "driverError.log").exists()


def test_a_folder_named_like_the_artifact_is_ignored(tmp_path):
    before = fastexit.snapshot(tmp_path, (LOG,))
    (tmp_path / "driverError.log").mkdir()
    assert fastexit.hints(tmp_path, (LOG,), before, ran=1) == []


def test_an_artifact_path_cannot_leave_the_game_folder(tmp_path):
    game = tmp_path / "game"
    game.mkdir()
    outside = fastexit.Artifact("../driverError.log", 20, "no")
    before = fastexit.snapshot(game, (outside,))
    (tmp_path / "driverError.log").write_text("x")
    assert fastexit.hints(game, (outside,), before, ran=1) == []


# ---- the launch ---------------------------------------------------------------------------------
def _genshin(tmp_path, events):
    backend = direct.GenshinBackend(make_context(tmp_path, "direct-genshin", {}))
    backend.ctx.emit = events.append
    backend._watch = RuntimeWatch()
    return backend


def test_genshin_lists_driver_error_log():
    names = [a.path for a in direct.GenshinBackend.fast_exit_artifacts]
    assert "driverError.log" in names


def test_genshin_quick_exit_with_driver_error_log_says_what_to_try(tmp_path):
    events = []
    backend = _genshin(tmp_path, events)
    game = tmp_path / "game"
    game.mkdir()
    backend._begin_fast_exit_watch(game)
    (game / "driverError.log").write_text("driver error")
    backend._launch_started = time.monotonic() - 3
    assert backend._checked_launch_exit(0) == 0
    texts = [e.message for e in events if e.kind == "status"]
    assert any("driverError.log" in t for t in texts), texts


def test_genshin_long_session_gives_no_hint(tmp_path):
    events = []
    backend = _genshin(tmp_path, events)
    game = tmp_path / "game"
    game.mkdir()
    backend._begin_fast_exit_watch(game)
    (game / "driverError.log").write_text("driver error")
    backend._launch_started = time.monotonic() - 600
    backend._checked_launch_exit(0)
    assert not [e for e in events if e.kind == "status"]


def test_a_game_without_a_table_entry_gives_no_hint(tmp_path):
    events = []
    backend = direct.StarRailBackend(make_context(tmp_path, "direct-hsr", {}))
    backend.ctx.emit = events.append
    backend._watch = RuntimeWatch()
    backend._begin_fast_exit_watch(tmp_path)
    (tmp_path / "driverError.log").write_text("driver error")
    backend._launch_started = time.monotonic()
    backend._checked_launch_exit(0)
    assert not [e for e in events if e.kind == "status"]


def test_no_watch_started_means_no_hint(tmp_path):
    events = []
    backend = _genshin(tmp_path, events)
    backend._launch_started = time.monotonic()
    assert backend._checked_launch_exit(1) == 1
    assert not [e for e in events if e.kind == "status"]
