# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A command that works on a game first settles a Move that a crash cut off, as the window does.

Otherwise a menu or Steam shortcut finds no game where the settings still point, and an install
downloads a second copy there.
"""

from __future__ import annotations

import os

import pytest

from nadare import app
from nadare.core import paths, process, relocate
from nadare.core.config import Config


@pytest.fixture
def moved(tmp_path, monkeypatch):
    """A game whose Move was killed right after the rename, and what each command gets to see."""
    for fn in (paths.data_dir, paths.config_dir, paths.state_dir, paths.cache_dir):
        assert str(fn()).startswith(str(tmp_path))  # never the real home
    src, dst = tmp_path / "old" / "PGR", tmp_path / "new" / "PGR"
    src.mkdir(parents=True)
    dst.parent.mkdir()
    (src / "game.exe").write_text("MZ")
    cfg = Config.load(paths.config_file())
    cfg.add_profile("pgr", backend="direct-pgr", title="PGR", install_dir=str(src))
    relocate.begin_move(cfg.profiles["pgr"], src, dst)
    cfg.save()
    os.rename(src, dst)
    seen: list[str] = []

    def command(_args, config, name, _cancel, _emit):
        seen.append(config.profiles[name]["install_dir"])
        return 0

    monkeypatch.setattr(app, "_run_backend_command", command)
    return src, dst, seen


def _saved() -> dict:
    return Config.load(paths.config_file()).profiles["pgr"]


@pytest.mark.parametrize("command", ["launch", "install", "update"])
def test_the_command_finds_the_game_where_it_is(moved, command):
    _src, dst, seen = moved
    assert app.run_cli([command, "-p", "pgr"]) == 0
    assert seen == [str(dst)]
    assert _saved()["install_dir"] == str(dst)
    assert relocate.MOVE_IN_PROGRESS not in _saved()


def test_a_move_that_still_runs_is_left_alone(moved):
    src, _dst, _seen = moved
    with process.OperationLock("pgr"):
        app.run_cli(["install", "-p", "pgr"])
    assert _saved()["install_dir"] == str(src)
    assert relocate.MOVE_IN_PROGRESS in _saved()


def test_remove_deletes_the_game_where_it_is(moved):
    _src, dst, _seen = moved
    app.run_cli(["remove", "-p", "pgr", "--delete-install-dir", "--yes"])
    saved = Config.load(paths.config_file()).profiles
    # Gone with its files, or kept because a check refused: never forgotten with files left.
    assert dst.exists() == ("pgr" in saved)
    assert "pgr" not in saved or saved["pgr"]["install_dir"] == str(dst)


def test_status_changes_nothing(moved):
    src, _dst, _seen = moved
    app.run_cli(["status", "-p", "pgr"])
    assert _saved()["install_dir"] == str(src)


def test_a_config_without_unfinished_work_costs_nothing(moved, monkeypatch):
    from nadare.core import libraries

    cfg = Config.load(paths.config_file())
    del cfg.profiles["pgr"][relocate.MOVE_IN_PROGRESS]
    cfg.save()
    monkeypatch.setattr(libraries, "finish_interrupted", lambda *_a: pytest.fail("not needed"))
    assert app.run_cli(["launch", "-p", "pgr"]) == 0


def test_a_failed_settle_never_stops_the_command(moved, monkeypatch):
    from nadare.core import libraries

    def broken(_config):
        raise OSError("read-only")

    monkeypatch.setattr(libraries, "settle_interrupted", broken)
    assert app.run_cli(["launch", "-p", "pgr"]) == 0
