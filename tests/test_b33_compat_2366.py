# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2366: libraries on bind mounts, btrfs/bcachefs/CIFS mount roots, fstab escapes, CZN wording.

Same fake root as tests/test_b33_compat_2364.py: ``{R}`` in a mountinfo line is the fake root.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_b33_compat_2364 import _check, _root, _users


def _emptied(root: Path, point: str) -> Path:
    folder = root / point
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "Genshin"


# ---- 1. a mounted folder bind shows real contents --------------------------------------------


def test_an_emptied_library_on_an_fstab_bind_in_mnt_offers_install(tmp_path, monkeypatch):
    root = _root(
        tmp_path,
        monkeypatch,
        "40 22 8:17 / {R}/data rw - ext4 /dev/sdb1 rw",
        "41 22 8:17 /games {R}/mnt/games rw - ext4 /dev/sdb1 rw",
    )
    (root / "data" / "games").mkdir(parents=True)
    assert _check(_emptied(root, "mnt/games")) is None


def test_an_emptied_library_on_an_fstab_bind_in_srv_offers_install(tmp_path, monkeypatch):
    root = _root(
        tmp_path,
        monkeypatch,
        "40 22 8:17 / {R}/data rw - ext4 /dev/sdb1 rw",
        "41 22 8:17 /games {R}/srv/games rw - ext4 /dev/sdb1 rw",
    )
    assert _check(_emptied(root, "srv/games")) is None


def test_a_flatpak_grant_of_a_folder_on_a_mounted_host_drive_offers_install(
    tmp_path, monkeypatch
):
    root = _root(tmp_path, monkeypatch, "50 22 8:17 /games {R}/data/games rw - ext4 /dev/sdb1 rw")
    assert _check(_emptied(root, "data/games")) is None


# ---- 2. whole file systems are not folder binds ----------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        r"60 22 0:40 /@my\040games {R}/mnt/games rw - btrfs /dev/sdb1 rw,subvol=/@my\040games",
        "60 22 0:40 /@games {R}/mnt/games rw - btrfs /dev/sdb1 rw,subvolid=257",
        "60 22 0:40 /subvols/games {R}/mnt/games rw - bcachefs /dev/sdb1 rw",
        "60 22 0:40 /Games {R}/mnt/games rw - cifs //nas/share rw,vers=3.1.1",
    ],
    ids=["btrfs-escaped-subvol", "btrfs-subvolid-only", "bcachefs-subvolume", "cifs-subfolder"],
)
def test_an_emptied_library_on_a_whole_file_system_offers_install(tmp_path, monkeypatch, line):
    root = _root(tmp_path, monkeypatch, line)
    assert _check(_emptied(root, "mnt/games")) is None


def test_btrfs_subvol_option_is_unescaped():
    from nadare.core import storage

    assert not storage._is_folder_bind("/@my games", "/mnt/games", r"rw,subvol=/@my\040games")
    assert storage._is_folder_bind("/@/data/games", "/data/games", "rw,subvol=/@")
    assert storage._is_folder_bind("/data/games", "/data/games", "rw")
    assert not storage._is_folder_bind("/games", "/data/games", "rw")
    assert not storage._is_folder_bind("/", "/data/games", "rw")


# ---- 3. the prefix repair follows ------------------------------------------------------------


def test_prefix_repair_removes_a_link_into_a_folder_deleted_on_an_fstab_bind(
    tmp_path, monkeypatch
):
    from nadare.core import umuprefix

    root = _root(
        tmp_path,
        monkeypatch,
        "40 22 8:17 / {R}/data rw - ext4 /dev/sdb1 rw",
        "41 22 8:17 /games {R}/mnt/games rw - ext4 /dev/sdb1 rw",
    )
    (root / "mnt" / "games").mkdir(parents=True)
    users = _users(tmp_path / "prefix")
    gone = root / "mnt" / "games" / "Genshin" / "prefix" / "pfx" / "drive_c" / "users" / "u"
    (users / "steamuser").symlink_to(gone)
    assert umuprefix.repair_users(tmp_path / "prefix") == [users / "steamuser"]


# ---- 4. fstab escapes ------------------------------------------------------------------------


def test_a_backslash_before_8_or_9_in_fstab_is_kept_as_text():
    from nadare.core import storage

    assert storage._unescape(r"/mnt/a\890") == r"/mnt/a\890"
    assert storage._unescape(r"/mnt/my\040games") == "/mnt/my games"


# ---- 5. CZN sealed copy: try again first -----------------------------------------------------


def test_czn_sealed_copy_message_asks_to_try_again_before_logging_in():
    from nadare.backends.czn.backend_parts import auth

    text = auth.SEALED_UNREADABLE_MESSAGE
    assert text.index("Launch again") < text.index("log in again")


# ---- unplugged drives behind a Flatpak grant of a host folder still read as lost -------------


@pytest.mark.parametrize(
    ("line", "point"),
    [
        ("50 22 8:1 {R}/mnt {R}/mnt rw - ext4 /dev/sda1 rw", "mnt/games"),
        ("50 22 8:1 {R}/data {R}/data rw - ext4 /dev/sda1 rw", "data"),
        ("50 22 8:1 {R}/data {R}/data rw - ext4 /dev/sda1 rw", "data/games"),
    ],
    ids=["mnt-grant-drive-in-mnt", "data-grant-drive-at-data", "data-grant-drive-in-data"],
)
def test_a_flatpak_grant_over_an_unplugged_drive_is_still_missing(
    tmp_path, monkeypatch, line, point
):
    root = _root(tmp_path, monkeypatch, line)
    problem = _check(_emptied(root, point), recorded=True)
    assert problem is not None and problem.reason == "missing_folder"


# ---- round 5: whole btrfs subvolumes named like their mount point, ostree /var binds ---------


def test_a_btrfs_subvolume_mounted_at_its_own_name_is_a_whole_file_system():
    from nadare.core import storage

    assert not storage._is_folder_bind("/data", "/data", "rw,subvolid=257,subvol=/data")
    assert not storage._is_folder_bind("/home", "/home", "rw,subvolid=257,subvol=/home")


def test_an_emptied_library_on_a_btrfs_subvolume_named_like_its_mount_point_offers_install(
    tmp_path, monkeypatch
):
    line = "60 22 0:31 {R}/data {R}/data rw - btrfs /dev/sdb1 rw,subvol={R}/data"
    root = _root(tmp_path, monkeypatch, line)
    assert _check(_emptied(root, "data")) is None


def test_an_ostree_var_bind_is_a_folder_bind():
    from nadare.core import storage

    assert storage._is_folder_bind("/ostree/deploy/fedora/var/mnt", "/var/mnt", "rw")
    assert storage._is_folder_bind(
        "/root/ostree/deploy/fedora/var/mnt", "/var/mnt", "rw,subvolid=256,subvol=/root"
    )
    assert not storage._is_folder_bind("/games", "/var/mnt/games", "rw")


@pytest.mark.parametrize(
    "line",
    [
        "50 22 8:3 /ostree/deploy/fedora{R}/var/mnt {R}/var/mnt rw - xfs /dev/sda3 rw",
        "50 22 0:30 /root/ostree/deploy/fedora{R}/var/mnt {R}/var/mnt rw - btrfs /dev/sda3 "
        "rw,subvolid=256,subvol=/root",
    ],
    ids=["xfs", "btrfs"],
)
def test_an_unplugged_drive_in_var_mnt_under_a_flatpak_on_fedora_atomic_is_still_missing(
    tmp_path, monkeypatch, line
):
    root = _root(tmp_path, monkeypatch, line)
    problem = _check(_emptied(root, "var/mnt/games"), recorded=True)
    assert problem is not None and problem.reason == "missing_folder"
