# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2364: drives mounted at /media/<name> or /mnt, bind mounts, kept prefix links, CZN sealed copy.

Each test fakes a root file system under ``tmp_path / "root"``: the mount table names folders
there, and the lexical "folder drives are mounted in" rule sees paths relative to that root.
A bind's root field is a path on the source file system; for a host folder on the root file
system it is written under the fake root too.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

PLAYED = {"last_played": "2026-12-01T10:00:00"}


def _root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *mounts: str) -> Path:
    """A fake root with ``mounts`` (mountinfo lines, ``{R}`` = the fake root) and no fstab."""
    from nadare.core import storage

    root = tmp_path / "root"
    home = root / "home" / "u"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for name in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / f"xdg_{name.lower()}"))
    fstab = tmp_path / "fstab"
    fstab.write_text("", encoding="utf-8")
    lines = [f"22 1 8:1 / {root} rw,relatime - ext4 /dev/sda1 rw"]
    lines += [m.format(R=root) for m in mounts]
    info = tmp_path / "mountinfo"
    info.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(storage, "FSTAB", fstab, raising=False)
    monkeypatch.setattr(storage, "MOUNTINFO", info)
    monkeypatch.setattr(storage, "_SYSTEM_MOUNTS", frozenset({str(root), str(root / "run")}))
    real_rule = storage._is_drive_root

    def mapped(path: Path) -> bool:
        path = Path(path)
        if path != root and root not in path.parents:
            return False
        return real_rule(Path("/") / path.relative_to(root))

    monkeypatch.setattr(storage, "_is_drive_root", mapped)
    storage.clear_cache()
    return root


def _check(path: Path, *, recorded=False):
    from nadare.core import storage

    profile = {"installed_paths": {"install_dir": str(path)}} if recorded else PLAYED
    return storage.check_profile_storage(profile, install_dir=path)


# ---- 1. a folder that is itself a mounted drive is a drive that is there --------------------


def test_a_game_folder_deleted_on_a_drive_mounted_at_media_name_offers_install(
    tmp_path, monkeypatch
):
    root = _root(tmp_path, monkeypatch, "40 22 8:17 / {R}/media/data rw - ext4 /dev/sdb1 rw")
    (root / "media" / "data" / "Other").mkdir(parents=True)
    assert _check(root / "media" / "data" / "Genshin") is None


def test_an_emptied_library_on_a_drive_mounted_at_media_name_offers_install(
    tmp_path, monkeypatch
):
    root = _root(tmp_path, monkeypatch, "40 22 8:17 / {R}/media/data2 rw - ext4 /dev/sdb1 rw")
    (root / "media" / "data2" / "Games").mkdir(parents=True)
    assert _check(root / "media" / "data2" / "Games" / "Genshin") is None


def test_an_emptied_library_on_a_steamos_sd_card_offers_install(tmp_path, monkeypatch):
    root = _root(
        tmp_path,
        monkeypatch,
        "30 22 0:25 / {R}/run rw - tmpfs tmpfs rw",
        "41 30 179:1 / {R}/run/media/mmcblk0p1 rw - ext4 /dev/mmcblk0p1 rw",
    )
    sd = root / "run" / "media" / "mmcblk0p1"
    (sd / "Games").mkdir(parents=True)
    assert _check(sd / "Games" / "Genshin") is None
    assert _check(sd / "Genshin") is None


def test_a_game_folder_deleted_on_a_drive_mounted_at_mnt_offers_install(tmp_path, monkeypatch):
    root = _root(tmp_path, monkeypatch, "40 22 8:17 / {R}/mnt rw - ext4 /dev/sdb1 rw")
    (root / "mnt").mkdir()
    assert _check(root / "mnt" / "Genshin") is None


def test_an_unplugged_udisks_drive_is_still_missing(tmp_path, monkeypatch):
    root = _root(tmp_path, monkeypatch, "30 22 0:25 / {R}/run rw - tmpfs tmpfs rw")
    (root / "run" / "media" / "u").mkdir(parents=True)
    problem = _check(root / "run" / "media" / "u" / "SD" / "Genshin", recorded=True)
    assert problem is not None and problem.reason == "missing_folder"


# ---- 3. bind mounts of a folder are not drives ----------------------------------------------


def test_silverblue_mnt_drive_unplugged_is_missing(tmp_path, monkeypatch):
    """/mnt links to /var/mnt and /var is a bind mount of the ostree deployment's var."""
    root = _root(
        tmp_path,
        monkeypatch,
        "45 22 8:1 /ostree/deploy/fedora/var {R}/var rw - ext4 /dev/sda1 rw",
    )
    (root / "var" / "mnt" / "games").mkdir(parents=True)
    os.symlink("var/mnt", root / "mnt")
    problem = _check(root / "mnt" / "games" / "Genshin", recorded=True)
    assert problem is not None and problem.reason == "missing_folder"


def test_an_empty_mount_point_in_var_mnt_on_its_own_var_partition_is_missing(
    tmp_path, monkeypatch
):
    root = _root(tmp_path, monkeypatch, "45 22 8:3 / {R}/var rw - ext4 /dev/sda3 rw")
    (root / "var" / "mnt" / "games").mkdir(parents=True)
    problem = _check(root / "var" / "mnt" / "games" / "Genshin", recorded=True)
    assert problem is not None and problem.reason == "missing_folder"


def test_a_flatpak_grant_of_an_empty_host_folder_is_missing(tmp_path, monkeypatch):
    """flatpak override --filesystem=/data/games bind-mounts the host's empty folder."""
    root = _root(
        tmp_path, monkeypatch, "50 22 8:1 {R}/data/games {R}/data/games rw - ext4 /dev/sda1 rw"
    )
    (root / "data" / "games").mkdir(parents=True)
    problem = _check(root / "data" / "games" / "Genshin", recorded=True)
    assert problem is not None and problem.reason == "missing_folder"


def test_a_flatpak_grant_of_a_host_folder_on_btrfs_is_missing(tmp_path, monkeypatch):
    root = _root(
        tmp_path,
        monkeypatch,
        "50 22 0:31 /@{R}/data/games {R}/data/games rw - btrfs /dev/sda2 rw,subvol=/@",
    )
    (root / "data" / "games").mkdir(parents=True)
    problem = _check(root / "data" / "games" / "Genshin", recorded=True)
    assert problem is not None and problem.reason == "missing_folder"


def test_a_flatpak_grant_of_a_mounted_host_drive_is_a_drive(tmp_path, monkeypatch):
    root = _root(tmp_path, monkeypatch, "50 22 8:17 / {R}/data/games rw - ext4 /dev/sdb1 rw")
    (root / "data" / "games" / "Library").mkdir(parents=True)
    assert _check(root / "data" / "games" / "Library" / "Genshin") is None
    assert _check(root / "data" / "games" / "Genshin") is None


def test_an_emptied_library_on_a_btrfs_subvolume_mount_offers_install(tmp_path, monkeypatch):
    """openSUSE mounts /srv as its own subvolume: the mount's root is the subvolume."""
    root = _root(
        tmp_path,
        monkeypatch,
        "46 22 0:31 /@/srv {R}/srv rw - btrfs /dev/sda2 rw,subvolid=260,subvol=/@/srv",
    )
    (root / "srv" / "games" / "Library").mkdir(parents=True)
    assert _check(root / "srv" / "games" / "Library" / "Genshin") is None


# ---- 2. the prefix repair follows the same rule; a kept link is named ------------------------


def _users(prefix: Path) -> Path:
    users = prefix / "pfx" / "drive_c" / "users"
    users.mkdir(parents=True)
    return users


def test_prefix_repair_removes_a_link_into_a_folder_deleted_on_a_mounted_media_drive(
    tmp_path, monkeypatch
):
    from nadare.core import umuprefix

    root = _root(tmp_path, monkeypatch, "40 22 8:17 / {R}/media/data rw - ext4 /dev/sdb1 rw")
    (root / "media" / "data" / "Other").mkdir(parents=True)
    users = _users(tmp_path / "prefix")
    target = root / "media" / "data" / "Genshin" / "prefix" / "pfx" / "drive_c" / "users" / "u"
    (users / "steamuser").symlink_to(target)
    assert umuprefix.repair_users(tmp_path / "prefix") == [users / "steamuser"]


def test_prefix_repair_still_keeps_a_link_into_an_unplugged_udisks_drive(tmp_path, monkeypatch):
    from nadare.core import umuprefix

    root = _root(tmp_path, monkeypatch, "30 22 0:25 / {R}/run rw - tmpfs tmpfs rw")
    (root / "run" / "media" / "u").mkdir(parents=True)
    users = _users(tmp_path / "prefix")
    (users / "steamuser").symlink_to(root / "run" / "media" / "u" / "SD" / "saves")
    assert umuprefix.repair_users(tmp_path / "prefix") == []
    kept = umuprefix.kept_links(tmp_path / "prefix")
    assert kept == [(users / "steamuser", str(root / "run" / "media" / "u" / "SD" / "saves"))]


def test_the_umu_prefix_hint_does_not_promise_a_repair_of_a_kept_link():
    from nadare.core import umu

    hint = umu.prefix_hint([(Path("/p/pfx/drive_c/users/steamuser"), "/run/media/u/SD/saves")])
    assert "/p/pfx/drive_c/users/steamuser" in hint
    assert "/run/media/u/SD/saves" in hint
    assert "connect" in hint.lower()
    assert umu.prefix_hint([]) == umu.PREFIX_HINT


# ---- 4. CZN: a sealed copy that does not open here -----------------------------------------


def test_czn_with_a_sealed_copy_that_does_not_open_says_so(monkeypatch):
    from nadare.backends.czn.backend_parts import auth
    from nadare.core.backends import BackendError

    class Store:
        keyring_available = False
        secure = True
        sealed_copy = True

        def has_sealed_copy(self, profile: str) -> bool:
            return self.sealed_copy

    class Ctx:
        name = "czn"

    class Fake(auth.AuthMixin):  # type: ignore[misc,valid-type]
        _restore_code = auth.RESTORE_KEYRING_UNREADABLE
        ctx = Ctx()

        def _store(self):
            return Store()

    with pytest.raises(BackendError) as info:
        Fake()._raise_login_required()
    assert str(info.value) == auth.SEALED_UNREADABLE_MESSAGE

    Store.sealed_copy = False
    with pytest.raises(BackendError) as info:
        Fake()._raise_login_required()
    assert str(info.value) == auth.NO_KEYRING_HERE_MESSAGE


def test_secret_store_reports_a_sealed_copy(tmp_path, monkeypatch):
    from nadare.core import sealed, secrets

    monkeypatch.setattr(sealed, "path_for", lambda account: tmp_path / f"{account}.cred")
    store = secrets.SecretStore.__new__(secrets.SecretStore)
    store.sealed = True
    store._kind = "czn"
    assert store.has_sealed_copy("p") is False
    (tmp_path / "czn:p.cred").write_text("blob", encoding="utf-8")
    assert store.has_sealed_copy("p") is True
    store.sealed = False
    assert store.has_sealed_copy("p") is False
