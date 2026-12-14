# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2362: more b33 setups that the missing-drive checks, the prefix repair and CZN sign-in broke."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest


def _tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mountinfo: str = "") -> Path:
    """Empty fstab, a root-only mountinfo (plus ``mountinfo``), a home folder in tmp_path."""
    from nadare.core import storage

    for name in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / f"xdg_{name.lower()}"))
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    fstab = tmp_path / "fstab"
    fstab.write_text("", encoding="utf-8")
    info = tmp_path / "mountinfo"
    info.write_text("22 1 0:20 / / rw,relatime - ext4 /dev/sda1 rw\n" + mountinfo, "utf-8")
    monkeypatch.setattr(storage, "FSTAB", fstab, raising=False)
    monkeypatch.setattr(storage, "MOUNTINFO", info)
    storage.clear_cache()
    return home


PLAYED = {"last_played": "2026-12-01T10:00:00"}


# ---- 1. an emptied folder is not a lost drive ----------------------------------------------


def test_deleting_the_only_game_in_a_home_folder_offers_install_again(tmp_path, monkeypatch):
    from nadare.core import storage

    home = _tables(tmp_path, monkeypatch)
    games = home / "Games"
    games.mkdir()
    game = games / "Foo"
    assert storage.check_profile_storage(PLAYED, install_dir=game) is None
    game.mkdir()  # made again: still fine
    assert storage.check_profile_storage(PLAYED, install_dir=game) is None


def test_deleting_the_only_game_on_a_mounted_drive_offers_install_again(tmp_path, monkeypatch):
    from nadare.core import storage

    ssd = tmp_path / "ssd"
    ssd.mkdir()
    _tables(tmp_path, monkeypatch, f"40 22 8:17 / {ssd} rw,relatime - ext4 /dev/sdb1 rw\n")
    assert storage.check_profile_storage(PLAYED, install_dir=ssd / "Foo") is None
    assert storage.check_profile_storage(PLAYED, install_dir=ssd) is None


def test_an_empty_mount_point_outside_home_with_no_drive_is_still_missing(tmp_path, monkeypatch):
    from nadare.core import storage

    _tables(tmp_path, monkeypatch)
    (tmp_path / "hdd").mkdir()
    profile = {"installed_paths": {"install_dir": str(tmp_path / "hdd" / "Foo")}}
    problem = storage.check_profile_storage(profile, install_dir=tmp_path / "hdd" / "Foo")
    assert problem is not None and problem.reason == "missing_folder"


def test_an_empty_leftover_folder_on_a_runtime_tmpfs_is_still_missing(tmp_path, monkeypatch):
    """udisks can leave /run/media/<user>/<label> empty; /run itself is a mounted tmpfs."""
    from nadare.core import storage

    run = tmp_path / "run"
    media = run / "media" / "u"
    (media / "HDD").mkdir(parents=True)
    _tables(tmp_path, monkeypatch, f"30 22 0:25 / {run} rw,nosuid - tmpfs tmpfs rw\n")
    monkeypatch.setattr(storage, "_SYSTEM_MOUNTS", frozenset({str(run)}))
    profile = {"installed_paths": {"install_dir": str(media / "HDD" / "Foo")}}
    problem = storage.check_profile_storage(profile, install_dir=media / "HDD" / "Foo")
    assert problem is not None and problem.reason == "missing_folder"


# ---- 2. a symbolic link to an unplugged drive -----------------------------------------------


def test_a_library_linked_to_an_unplugged_drive_is_missing(tmp_path, monkeypatch):
    from nadare.core import storage

    home = _tables(tmp_path, monkeypatch)
    media = tmp_path / "media" / "u"
    media.mkdir(parents=True)
    (home / "Games").symlink_to(media / "HDD" / "Games")
    real_root = storage._is_drive_root
    monkeypatch.setattr(storage, "_is_drive_root", lambda p: p == media or real_root(p))
    profile = {"installed_paths": {"install_dir": str(home / "Games" / "Foo")}}
    problem = storage.check_profile_storage(profile, install_dir=home / "Games" / "Foo")
    assert problem is not None and problem.reason == "missing_folder"


def test_a_prefix_linked_to_an_empty_mount_point_is_missing(tmp_path, monkeypatch):
    from nadare.core import storage

    home = _tables(tmp_path, monkeypatch)
    (tmp_path / "hdd").mkdir()
    (home / "Prefixes").mkdir()
    (home / "Prefixes" / "X").symlink_to(tmp_path / "hdd" / "X")
    profile = {"installed_paths": {"prefix": str(home / "Prefixes" / "X")}}
    problem = storage.check_profile_storage(profile, prefix=home / "Prefixes" / "X")
    assert problem is not None and problem.reason == "missing_folder"
    assert problem.kind == "prefix"


def test_a_profiles_prefix_linked_to_an_unplugged_drive_is_missing(tmp_path, monkeypatch):
    from nadare.core import paths, storage

    _tables(tmp_path, monkeypatch)
    (tmp_path / "hdd").mkdir()
    root = paths.profiles_dir()
    root.mkdir(parents=True, exist_ok=True)
    (root / "pfx").symlink_to(tmp_path / "hdd" / "pfx")
    profile = {"installed_paths": {"prefix": str(root / "pfx")}}
    problem = storage.check_profile_storage(profile, prefix=root / "pfx")
    assert problem is not None and problem.reason == "missing_folder"


# ---- 3. a prefix reset next to the game on the same drive ----------------------------------


def test_a_deleted_prefix_next_to_the_game_on_a_mounted_drive_is_made_again(tmp_path, monkeypatch):
    from nadare.core import storage

    ssd = tmp_path / "ssd"
    game = ssd / "Games" / "X"
    game.mkdir(parents=True)
    (game / "game.exe").write_bytes(b"MZ")
    (ssd / "Prefixes").mkdir()
    _tables(tmp_path, monkeypatch, f"40 22 8:17 / {ssd} rw,relatime - ext4 /dev/sdb1 rw\n")
    profile = dict(PLAYED, installed_paths={"install_dir": str(game)})
    problem = storage.check_profile_storage(
        profile, install_dir=game, prefix=ssd / "Prefixes" / "X"
    )
    assert problem is None


# ---- 4. prefix repair keeps links to a drive that is away ----------------------------------


def _users(prefix: Path) -> Path:
    users = prefix / "pfx" / "drive_c" / "users"
    users.mkdir(parents=True)
    return users


def test_prefix_repair_keeps_a_user_link_to_an_unplugged_drive(tmp_path, monkeypatch):
    from nadare.core import umuprefix

    _tables(tmp_path, monkeypatch)
    (tmp_path / "hdd").mkdir()
    users = _users(tmp_path / "prefix")
    (users / "steamuser").symlink_to(tmp_path / "hdd" / "saves")
    assert umuprefix.repair_users(tmp_path / "prefix") == []
    assert (users / "steamuser").is_symlink()


def test_prefix_repair_still_removes_a_link_to_a_deleted_folder(tmp_path, monkeypatch):
    from nadare.core import umuprefix

    home = _tables(tmp_path, monkeypatch)
    (home / "keep").write_text("x", encoding="utf-8")
    users = _users(tmp_path / "prefix")
    (users / "steamuser").symlink_to(home / "saves-deleted")
    assert umuprefix.repair_users(tmp_path / "prefix") == [users / "steamuser"]
    assert not os.path.lexists(users / "steamuser")


# ---- 5. CZN without a Secret Service ----------------------------------------------------------


def test_czn_with_no_keyring_in_this_session_asks_to_log_in_first(monkeypatch):
    from nadare.backends.czn.backend_parts import auth
    from nadare.core.backends import BackendError

    class Store:
        keyring_available = False
        secure = True

    class Fake(auth.AuthMixin):  # type: ignore[misc,valid-type]
        _restore_code = auth.RESTORE_KEYRING_UNREADABLE

        def _store(self):
            return Store()

    with pytest.raises(BackendError) as info:
        Fake()._raise_login_required()
    text = str(info.value)
    assert text.startswith("No saved STOVE login")
    assert "Log in first" in text.split(".")[1] + text.split(".")[2]

    Store.keyring_available = True
    with pytest.raises(BackendError) as info:
        Fake()._raise_login_required()
    assert str(info.value) == auth.KEYRING_UNREADABLE_MESSAGE


# ---- 6. one wake thread per automount --------------------------------------------------------


def test_a_dead_automount_never_holds_more_than_one_wake_thread(monkeypatch):
    from nadare.core import storage

    release = threading.Event()
    calls: list[Path] = []

    def hang(path: Path) -> None:
        calls.append(path)
        release.wait(10)

    monkeypatch.setattr(storage, "_poke", hang)
    monkeypatch.setattr(storage, "AUTOMOUNT_WAKE_SECONDS", 0.05)
    monkeypatch.setattr(storage, "_WAKE_RETRY_SECONDS", 0.0)
    storage.clear_cache()
    try:
        point = Path("/nas-2362")
        for _ in range(4):
            storage._wake_automount(point, point / "Game")
            time.sleep(0.01)
        assert len(calls) == 1
    finally:
        release.set()
        storage.clear_cache()


# ---- 7. webview2 reads the whole system.reg ------------------------------------------------


def test_webview2_finds_its_key_past_64_mib_of_system_reg(tmp_path):
    from nadare.core import webview2

    prefix = tmp_path / "pfx"
    folder = (
        prefix
        / "drive_c"
        / "Program Files (x86)"
        / "Microsoft"
        / "EdgeWebView"
        / "Application"
        / "120.0.1.2"
    )
    folder.mkdir(parents=True)
    (folder / "msedgewebview2.exe").write_bytes(b"MZ")
    pad = "[Software\\\\Pad] 1\n" + ('"v"="' + "x" * 1000 + '"\n') * (68 * 1024)
    (prefix / "system.reg").write_text(
        "WINE REGISTRY Version 2\n" + pad + "\n" + webview2._CLIENT_KEY + ' 1\n"pv"="120.0.1.2"\n',
        encoding="utf-8",
    )
    assert webview2.registered(prefix) is True
