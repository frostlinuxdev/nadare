# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Tests for three missing-drive guards that the b34 mutation check found unchecked.

Each test fails if its guard is removed: the root bind rule (#2366), a mount over a folder
bind (#2366), and the "removed here" mark compared as a path (#2368).
"""

from __future__ import annotations

from tests.test_b33_compat_2364 import _check, _root
from tests.test_b33_compat_2366 import _emptied
from tests.test_unsure_drive_2368 import _library, _profile


def test_a_whole_file_system_mounted_at_root_is_never_a_folder_bind():
    from nadare.core import storage

    assert not storage._is_folder_bind("/", "/", "rw")


def test_a_drive_mounted_over_a_folder_bind_hides_the_bind(tmp_path, monkeypatch):
    # A Flatpak grant of /mnt/games, then the drive mounted over it: the drive is there,
    # so an emptied folder on it offers Install again.
    root = _root(
        tmp_path,
        monkeypatch,
        "41 22 8:1 {R}/mnt/games {R}/mnt/games rw - ext4 /dev/sda1 rw",
        "50 41 8:17 / {R}/mnt/games rw - ext4 /dev/sdb1 rw",
    )
    assert _check(_emptied(root, "mnt/games")) is None


def test_the_removed_here_mark_matches_the_same_path_written_differently(tmp_path, monkeypatch):
    from nadare.core import storage

    game = _library(_root(tmp_path, monkeypatch))
    profile = _profile()
    profile[storage.REMOVED_HERE_KEY] = [str(game) + "/"]
    assert storage.check_profile_storage(profile, install_dir=game) is None
