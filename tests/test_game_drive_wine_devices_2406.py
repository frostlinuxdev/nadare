# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A game drive never uses a letter Wine has given to a disk (#2406).

Wine's mount manager gives each extra disk it finds a letter of its own and records it as a
device entry, ``d::`` -> ``/dev/sdb``, beside the ``d:`` folder link. At every start it rewrites
the folder links of those letters: a ``d:`` link Nadare made for the game folder is removed when
the disk on ``d::`` has no folder of its own (seen on a PC with a second disk, 2026-12-11: Nadare
logged drive D:, the prefix had no ``d:`` after start, and the publisher's launcher no longer
found Silver Palace). So a letter with a device entry is Wine's, and the game gets the next
free letter; the path written for the launcher must name that letter too.
"""

from __future__ import annotations

import os
from pathlib import Path

from nadare.core import gamedrive
from nadare.core.sources import silverpalace as sp


def _prefix(tmp_path: Path) -> Path:
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    devices = prefix / "dosdevices"
    devices.mkdir()
    os.symlink("../drive_c", devices / "c:")
    os.symlink("/", devices / "z:")
    return prefix


def _game(tmp_path: Path) -> Path:
    game = tmp_path / "install"
    game.mkdir()
    (game / "Game.exe").write_bytes(b"MZ")
    return game


def _device(prefix: Path, letter: str, dev: str) -> None:
    os.symlink(dev, prefix / "dosdevices" / f"{letter}::")


def test_a_letter_wine_gave_to_a_disk_is_skipped(tmp_path):
    prefix, game = _prefix(tmp_path), _game(tmp_path)
    _device(prefix, "d", "/dev/sdb")
    _device(prefix, "e", "/dev/sdb1")
    os.symlink(tmp_path, prefix / "dosdevices" / "e:")  # the disk's mount point
    assert gamedrive.ensure(prefix, game, "d", exe="Game.exe") == "f"
    assert os.readlink(prefix / "dosdevices" / "f:") == str(game)
    assert not os.path.lexists(prefix / "dosdevices" / "d:")


def test_an_old_link_on_a_disk_letter_is_not_reused(tmp_path):
    # b37 test builds linked d: before Wine claimed it; that link is Wine's to rewrite.
    prefix, game = _prefix(tmp_path), _game(tmp_path)
    _device(prefix, "d", "/dev/sdb")
    os.symlink(game, prefix / "dosdevices" / "d:")
    assert gamedrive.ensure(prefix, game, "d", exe="Game.exe") == "e"
    assert os.readlink(prefix / "dosdevices" / "e:") == str(game)


def test_the_launcher_path_names_the_letter_the_game_got(tmp_path):
    prefix, game = _prefix(tmp_path), _game(tmp_path)
    _device(prefix, "d", "/dev/sdb")
    os.symlink(game, prefix / "dosdevices" / "d:")  # an old link Wine will remove
    letter = gamedrive.ensure(prefix, game, "d", exe="Game.exe")
    assert sp.windows_path(prefix, game) == letter.upper() + ":\\"


def test_without_device_entries_the_preferred_letter_is_used(tmp_path):
    prefix, game = _prefix(tmp_path), _game(tmp_path)
    assert gamedrive.ensure(prefix, game, "d", exe="Game.exe") == "d"
