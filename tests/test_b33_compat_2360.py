# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2360: setups that work in b33 must keep working after the #2331 and #2319 checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core.config import Config


def _tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mountinfo: str = "") -> Path:
    from nadare.core import storage

    for name in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / f"xdg_{name.lower()}"))
    fstab = tmp_path / "fstab"
    fstab.write_text("", encoding="utf-8")
    info = tmp_path / "mountinfo"
    info.write_text("22 1 0:20 / / rw,relatime - ext4 /dev/sda1 rw\n" + mountinfo, "utf-8")
    monkeypatch.setattr(storage, "FSTAB", fstab, raising=False)
    monkeypatch.setattr(storage, "MOUNTINFO", info)
    storage.clear_cache()
    return info


# ---- 1. autofs ---------------------------------------------------------------------------


def test_a_game_on_a_mounted_share_of_an_indirect_autofs_map_is_fine(tmp_path, monkeypatch):
    """/net-style map: the map root stays autofs-only, the share is mounted one level down."""
    from nadare.core import storage

    root = tmp_path / "auto"
    install = root / "games" / "MyGame"
    install.mkdir(parents=True)
    (install / "game.exe").write_bytes(b"MZ")
    _tables(
        tmp_path,
        monkeypatch,
        f"40 22 0:50 / {root} rw,relatime - autofs auto.misc rw\n"
        f"41 40 0:51 / {root / 'games'} rw,relatime - nfs4 srv:/g rw\n",
    )
    assert storage.check_profile_storage(
        {"installed_paths": {"install_dir": str(install)}}, install_dir=install
    ) is None


def test_an_idle_automount_is_woken_and_then_checked(tmp_path, monkeypatch):
    """x-systemd.automount before first use: Nadare wakes it instead of refusing."""
    from nadare.core import storage

    mount = tmp_path / "nas"
    install = mount / "MyGame"
    install.mkdir(parents=True)
    (install / "game.exe").write_bytes(b"MZ")
    info = _tables(
        tmp_path, monkeypatch, f"55 22 0:42 / {mount} rw,relatime - autofs systemd-1 rw\n"
    )
    woken: list[Path] = []

    def wake(point: Path, target: Path) -> None:
        woken.append(point)
        with info.open("a", encoding="utf-8") as fh:
            fh.write(f"56 55 8:17 / {mount} rw,relatime - ext4 /dev/sdb1 rw\n")
        storage.clear_cache()

    monkeypatch.setattr(storage, "_wake_automount", wake)
    assert storage.check_profile_storage(
        {"installed_paths": {"install_dir": str(install)}}, install_dir=install
    ) is None
    assert woken == [mount]


def test_an_automount_that_does_not_wake_is_still_not_mounted(tmp_path, monkeypatch):
    from nadare.core import storage

    mount = tmp_path / "nas"
    mount.mkdir()
    _tables(tmp_path, monkeypatch, f"55 22 0:42 / {mount} rw,relatime - autofs systemd-1 rw\n")
    monkeypatch.setattr(storage, "_wake_automount", lambda point, target: None)
    problem = storage.check_profile_storage(
        {"installed_paths": {"install_dir": str(mount / "MyGame")}}, install_dir=mount / "MyGame"
    )
    assert problem is not None and problem.reason == "missing_folder"


def test_waking_an_automount_gives_up_after_a_timeout(tmp_path, monkeypatch):
    """A dead NAS must not hang the window: the wake waits a short, fixed time."""
    import threading
    import time

    from nadare.core import storage

    release = threading.Event()

    def hang(_path):
        release.wait(10)
        raise FileNotFoundError

    monkeypatch.setattr(storage, "AUTOMOUNT_WAKE_SECONDS", 0.2)
    monkeypatch.setattr(storage, "_poke", hang)
    start = time.monotonic()
    storage._wake_automount(tmp_path / "nas", tmp_path / "nas" / "MyGame")
    took = time.monotonic() - start
    release.set()
    assert took < 2


# ---- 2. a deleted folder on a drive that is there ----------------------------------------


def test_a_deleted_prefix_of_a_played_game_on_a_mounted_drive_is_missing_when_recorded(
    tmp_path, monkeypatch
):
    """Deleting the prefix to reset it: b33 made a new one at Play."""
    from nadare.core import storage

    _tables(tmp_path, monkeypatch)
    game = tmp_path / "Games" / "MyGame"
    game.mkdir(parents=True)
    (game / "game.exe").write_bytes(b"MZ")
    prefixes = tmp_path / "Games" / "prefixes"
    (prefixes / "other" / "drive_c").mkdir(parents=True)
    prefix = prefixes / "mygame"
    profile = {
        "backend": "wine",
        "exe_name": str(game / "game.exe"),
        "prefix": str(prefix),
        "last_played": "2026-11-01T10:00:00",
        "installed_paths": {"prefix": str(prefix)},
    }
    assert storage.check_profile_storage(profile, install_dir=game, prefix=prefix) is not None


def test_a_deleted_game_folder_inside_nadares_data_folder_is_missing_when_recorded(
    tmp_path, monkeypatch
):
    from nadare.core import paths, storage

    _tables(tmp_path, monkeypatch)
    install = paths.profiles_dir() / "osu" / "install"
    install.parent.mkdir(parents=True)
    profile = {"last_played": "x", "installed_paths": {"install_dir": str(install)}}
    assert storage.check_profile_storage(profile, install_dir=install) is not None


def test_a_played_game_whose_drive_folder_vanished_from_the_media_folder_is_missing(
    tmp_path, monkeypatch
):
    """A USB drive auto-mounted under /run/media/<user>: unplugged, its folder is removed."""
    from nadare.core import storage

    _tables(tmp_path, monkeypatch)
    media = tmp_path / "run" / "media" / "me"
    (media / "OtherDrive").mkdir(parents=True)
    install = media / "GAMES" / "MyGame"
    monkeypatch.setattr(storage, "_is_drive_root", lambda path: path == media)
    problem = storage.check_profile_storage(
        {"installed_paths": {"install_dir": str(install)}}, install_dir=install
    )
    assert problem is not None and problem.reason == "missing_folder"


def test_a_played_game_whose_mount_point_is_empty_is_missing(tmp_path, monkeypatch):
    from nadare.core import storage

    _tables(tmp_path, monkeypatch)
    mount = tmp_path / "games"
    mount.mkdir()
    install = mount / "Nadare" / "MyGame" / "install"
    problem = storage.check_profile_storage(
        {"installed_paths": {"install_dir": str(install)}}, install_dir=install
    )
    assert problem is not None and problem.reason == "missing_folder"


def test_the_drive_roots_are_where_drives_are_mounted():
    from nadare.core import storage

    for text in ("/", "/mnt", "/media", "/media/me", "/run/media", "/run/media/me"):
        assert storage._is_drive_root(Path(text)), text
    for text in ("/home/me", "/home/me/Games", "/mnt/games", "/run/media/me/USB", "/opt"):
        assert not storage._is_drive_root(Path(text)), text


# ---- 3. CLI remove -----------------------------------------------------------------------


def _missing_drive_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    _tables(tmp_path, monkeypatch)
    mount = tmp_path / "games"
    mount.mkdir()
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.add_profile(
        "gone",
        backend="wine",
        install_dir=str(mount / "MyGame"),
        installed_paths={"install_dir": str(mount / "MyGame")},
        prefix=str(mount / "prefix"),
        last_played="2026-11-01T10:00:00",
    )
    cfg.save()
    return path, mount


def test_cli_remove_on_a_missing_drive_names_the_way_out(tmp_path, monkeypatch, capsys):
    from nadare import app

    path, _mount = _missing_drive_profile(tmp_path, monkeypatch)
    code = app.run_cli(["-c", str(path), "remove", "-p", "gone", "--yes"])
    captured = capsys.readouterr()
    assert code == 1
    assert "--allow-missing-drive" in captured.out + captured.err
    assert "gone" in Config.load(path).profiles


def test_cli_remove_allow_missing_drive_removes_the_profile_and_keeps_the_mount_point(
    tmp_path, monkeypatch
):
    from nadare import app

    path, mount = _missing_drive_profile(tmp_path, monkeypatch)
    code = app.run_cli(
        [
            "-c",
            str(path),
            "remove",
            "-p",
            "gone",
            "--yes",
            "--allow-missing-drive",
        ]
    )
    assert code == 0
    assert "gone" not in Config.load(path).profiles
    assert mount.is_dir()


# ---- 4. .reg files larger than the read cap ----------------------------------------------


def test_a_reg_file_over_the_cap_is_never_cut_short(tmp_path):
    from nadare.core import atomicfile

    reg = tmp_path / "user.reg"
    body = "WINE REGISTRY Version 2\n" + ("x" * 1000 + "\n") * 2000
    reg.write_text(body, encoding="utf-8")
    with pytest.raises(OSError):
        atomicfile.read_regular_text(reg, max_bytes=1024, whole=True)
    assert atomicfile.read_regular_text(reg, max_bytes=1024) == body[:1024]
    assert reg.read_text(encoding="utf-8") == body
    assert atomicfile.REG_READ_LIMIT >= 512 * 1024 * 1024


def test_registry_writers_read_whole_files(monkeypatch, tmp_path):
    """winebus, winereg and netmarble write the text back, so a cut read would lose data."""
    import inspect

    from nadare.core import netmarble, winebus, winereg

    for module in (winebus, winereg, netmarble):
        source = inspect.getsource(module)
        calls = source.count("read_regular_text(")
        assert calls and source.count("whole=True") == calls, module.__name__
