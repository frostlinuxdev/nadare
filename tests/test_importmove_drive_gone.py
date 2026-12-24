# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Moving an existing install to another disk while the drive with the original disappears.

After the first folder was copied, the roll-back cannot tell that the original is safe, so it must
keep both the copy and the record. The next start then waits for the drive: it neither forgets the
copy nor moves it to where the drive used to be.
"""

from __future__ import annotations

import pytest

from nadare.core import importmove, relocate
from nadare.core.config import Config


@pytest.fixture
def broken_move(tmp_path, monkeypatch):
    """A move whose source drive goes away when the second folder starts."""
    cfg = Config.load(tmp_path / "config.json")
    drive = tmp_path / "drive"
    install, prefix = drive / "Game", drive / "prefix"
    install.mkdir(parents=True)
    (install / "game.pak").write_bytes(b"pak")
    (prefix / "drive_c").mkdir(parents=True)
    cfg.add_profile("g", backend="direct-wuwa", title="Game",
                    install_dir=str(install), prefix=str(prefix))
    cfg.save()
    library = tmp_path / "Games"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda src, dst: False)
    move = importmove.plan(cfg, "g", library)
    unplugged = tmp_path / "unplugged"
    real, calls = relocate.move_tree, []

    def move_tree(src, dst, **kwargs):
        calls.append(src)
        if len(calls) == 2:
            drive.rename(unplugged)
            drive.mkdir()  # the empty mount point stays
        return real(src, dst, **kwargs)

    monkeypatch.setattr(relocate, "move_tree", move_tree)
    with pytest.raises(relocate.RelocateError):
        importmove.run(move)
    return cfg, move, drive, unplugged


def test_the_record_of_the_copy_is_kept(broken_move):
    _cfg, move, _drive, _unplugged = broken_move
    assert (move.home / "install" / "game.pak").is_file()
    assert move.journal.is_file()


def test_the_next_start_waits_for_the_drive(broken_move):
    cfg, move, drive, _unplugged = broken_move
    notes = importmove.finish_interrupted(Config.load(cfg.path))
    assert list(drive.iterdir()) == []  # nothing is put on the empty mount point
    assert (move.home / "install" / "game.pak").is_file()
    assert move.journal.is_file()
    assert notes


def test_the_copy_goes_once_the_drive_is_back(broken_move):
    cfg, move, drive, unplugged = broken_move
    drive.rmdir()
    unplugged.rename(drive)
    importmove.finish_interrupted(Config.load(cfg.path))
    assert (drive / "Game" / "game.pak").read_bytes() == b"pak"
    assert not move.home.exists()
    assert not move.journal.exists()
