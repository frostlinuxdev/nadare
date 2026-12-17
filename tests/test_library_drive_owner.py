# SPDX-License-Identifier: GPL-3.0-or-later
"""A library on a Windows-format drive that belongs to another user is refused when added (#2328).

On NTFS, exFAT and FAT the mount gives every file one owner. When that is not the player (an
/etc/fstab line mounted as root), Wine refuses every prefix made there, so adding the library
would only fail later at install. Linux drives are not affected: a new folder there is the
player's own.
"""

from __future__ import annotations

import pytest

from nadare.core import fstype, libraries, prefixguard
from nadare.core.config import Config


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key.lower()))
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    drive = tmp_path / "drive"
    drive.mkdir()
    return Config.load(tmp_path / "config.json"), drive


def _drive(monkeypatch, kind, owned_by_me):
    monkeypatch.setattr(fstype, "fs_type", lambda path: kind)
    monkeypatch.setattr(fstype, "links_work", lambda path: True)
    if not owned_by_me:
        monkeypatch.setattr(prefixguard, "_my_uid", lambda: 4242)


def test_a_root_owned_ntfs_drive_is_refused_with_the_mount_fix(env, monkeypatch):
    cfg, drive = env
    _drive(monkeypatch, "fuseblk", owned_by_me=False)
    with pytest.raises(libraries.LibraryError) as info:
        libraries.add_library(cfg, drive / "Games")  # not made yet: its drive decides
    text = str(info.value)
    assert str(drive) in text
    assert "NTFS" in text and "another user" in text
    assert "sudo chown" not in text
    assert "uid=" not in text and "fstab" not in text  # no mount settings for players to edit
    assert "folder on a Linux drive" in text
    assert libraries.library_roots(cfg) == [libraries.default_root()]


def test_an_ntfs_drive_the_player_owns_is_accepted(env, monkeypatch):
    cfg, drive = env
    _drive(monkeypatch, "ntfs3", owned_by_me=True)
    assert libraries.add_library(cfg, drive) == drive.resolve()


def test_a_linux_drive_owned_by_root_is_still_accepted(env, monkeypatch):
    """A new folder on ext4 belongs to whoever makes it, so the drive's owner does not matter."""
    cfg, drive = env
    _drive(monkeypatch, "ext4", owned_by_me=False)
    assert libraries.add_library(cfg, drive / "Games") == (drive / "Games").resolve()
