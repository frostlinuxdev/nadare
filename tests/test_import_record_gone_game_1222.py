# SPDX-License-Identifier: GPL-3.0-or-later
"""Start-up recovery of a move into a library: the game may be gone, or the move still running."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nadare.core import importmove, process, relocate
from nadare.core.config import Config


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    cfg = Config.load(tmp_path / "config.json")
    library = tmp_path / "Games"
    library.mkdir()
    for name in ("a", "b"):
        install = tmp_path / "old" / name / "install"
        install.mkdir(parents=True)
        (install / "synthetic.pak").write_bytes(name.encode())
        prefix = tmp_path / "old" / name / "prefix"
        (prefix / "drive_c").mkdir(parents=True)
        cfg.add_profile(name, backend="direct-wuwa", title=name, install_dir=str(install),
                        prefix=str(prefix))
    cfg.save()
    return cfg, library


def _killed_before_the_commit(cfg, library):
    move = importmove.plan(cfg, "a", library)
    importmove.run(move)
    assert move.journal.is_file()
    return move


def test_the_record_of_a_removed_game_does_not_block_other_games(setup):
    cfg, library = setup
    move = _killed_before_the_commit(cfg, library)
    recorded = move.journal.read_bytes()
    cfg.remove_profile("a")
    cfg.save()

    notes = importmove.finish_interrupted(Config.load(cfg.path))

    assert not move.journal.exists()
    # Nothing in the library is touched, and the note says where the files and record are.
    for _key, _source, destination in move.trees:
        assert destination.is_dir()
        assert str(destination) in notes[0]
    aside = move.journal.with_name(move.journal.name + ".gone")
    assert str(aside) in notes[0]
    assert aside.read_bytes() == recorded
    importmove.run(importmove.plan(cfg, "b", library))


def test_an_earlier_record_set_aside_is_not_overwritten(setup):
    cfg, library = setup
    move = _killed_before_the_commit(cfg, library)
    cfg.remove_profile("a")
    aside = move.journal.with_name(move.journal.name + ".gone")
    aside.write_text("earlier", encoding="utf-8")
    importmove.finish_interrupted(cfg)
    assert aside.read_text(encoding="utf-8") == "earlier"
    assert not move.journal.exists()
    second = json.loads(aside.with_name(aside.name + "-2").read_text(encoding="utf-8"))
    assert second["profile"] == "a"


def test_a_move_into_a_library_that_still_runs_is_left_alone(setup):
    cfg, library = setup
    move = importmove.plan(cfg, "a", library)
    importmove.run(move)
    before = dict(cfg.profiles["a"])
    with process.OperationLock("a"):
        assert importmove.finish_interrupted(cfg) == []
    assert move.journal.is_file()
    assert cfg.profiles["a"] == before


def test_a_move_that_still_runs_is_left_alone(setup, tmp_path):
    cfg, _library = setup
    profile = cfg.profiles["a"]
    source = tmp_path / "old" / "a" / "prefix"
    relocate.begin_move(profile, source, tmp_path / "new" / "prefix")
    before = json.dumps(profile, sort_keys=True)
    with process.OperationLock("a"):
        assert relocate.finish_interrupted_moves(cfg.profiles) == []
    assert json.dumps(profile, sort_keys=True) == before
    relocate.finish_interrupted_moves(cfg.profiles)
    assert relocate.MOVE_IN_PROGRESS not in profile


def test_a_record_that_cannot_be_read_right_now_stays(setup, monkeypatch):
    cfg, library = setup
    move = _killed_before_the_commit(cfg, library)
    real_text, real_bytes = Path.read_text, Path.read_bytes

    def failing(real):
        def read(self, *args, **kwargs):
            if self == move.journal:
                raise OSError(5, "Input/output error")
            return real(self, *args, **kwargs)
        return read

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", failing(real_text))
        m.setattr(Path, "read_bytes", failing(real_bytes))
        notes = importmove.finish_interrupted(cfg)
    assert "kept" in notes[0]
    assert move.journal.is_file()
