# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Tests for #2331: missing or unmounted game drive must not read as not installed."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core.backends import BackendContext, BackendError, Status
from nadare.core.config import Config


def _write_mount_tables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fstab: str = "",
    mountinfo: str = "22 1 0:20 / / rw,relatime - ext4 /dev/sda1 rw\n",
) -> None:
    from nadare.core import storage

    fstab_file = tmp_path / "fstab"
    fstab_file.write_text(fstab, encoding="utf-8")
    mountinfo_file = tmp_path / "mountinfo"
    mountinfo_file.write_text(mountinfo, encoding="utf-8")
    monkeypatch.setattr(storage, "FSTAB", fstab_file, raising=False)
    monkeypatch.setattr(storage, "MOUNTINFO", mountinfo_file)
    storage.clear_cache()


def _ctx(name: str, cfg: Config) -> BackendContext:
    return BackendContext(name, cfg.profiles[name], cfg)


def _make_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    cfg = Config(path=tmp_path / "config.json")
    cfg.data["profiles"] = {}
    return cfg


# ---- 1-5: core/storage.py --------------------------------------------------


@pytest.mark.parametrize("folder", [".cache/nadare/runners", "Games/NIKKE", "Games/prefix"])
def test_atomic_home_allows_first_install(tmp_path, monkeypatch, folder):
    """#2479: Bazzite mounts the home subvolume at the target of the /home link."""
    from nadare.core import diskspace, storage

    root = tmp_path / "root"
    (root / "var/home/player").mkdir(parents=True)
    (root / "home").symlink_to("var/home")
    home = root / "home/player"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=(
            f"UUID=abc {root}/home btrfs subvol=home 0 0\n"
            f"UUID=abc {root}/var btrfs subvol=var 0 0\n"
        ),
        mountinfo=(
            "22 1 0:20 /root / ro - btrfs /dev/sda1 ro,subvol=/root\n"
            f"30 22 0:21 /var {root}/var rw - btrfs /dev/sda1 rw,subvol=/var\n"
            f"40 30 0:22 /home {root}/var/home rw - btrfs /dev/sda1 rw,subvol=/home\n"
        ),
    )
    target = home / folder
    if folder.endswith("runners"):
        diskspace.check_space(target, 1)
        target.mkdir(parents=True)
        diskspace.check_space(target, 1)
    elif folder.endswith("prefix"):
        storage.require_path(target, kind="prefix")
    else:
        storage.guard_install(SimpleNamespace(install_dir=lambda: target))
        assert storage.check_path(target) is None


@pytest.mark.parametrize("mount_type", ["fstab", "autofs"])
def test_own_folders_need_no_game_drive_but_removal_still_checks(tmp_path, monkeypatch, mount_type):
    """#2479: cache and data are created on demand, even with incomplete mount tables."""
    from nadare.core import diskspace, paths, storage

    _make_config(tmp_path, monkeypatch)
    drive = tmp_path / "disk"
    drive.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(drive))
    monkeypatch.setenv("XDG_DATA_HOME", str(drive / "share"))
    if mount_type == "fstab":
        _write_mount_tables(tmp_path, monkeypatch, fstab=f"UUID=abc {drive} ext4 defaults 0 2\n")
    else:
        _write_mount_tables(
            tmp_path, monkeypatch, mountinfo=f"55 22 0:42 / {drive} rw - autofs systemd-1 rw\n"
        )
    diskspace.check_space(paths.cache_dir() / "runners", 1)
    diskspace.check_files(paths.runners_dir(), 1)
    prefix = paths.profiles_dir() / "nikke/prefix"
    storage.require_path(prefix, kind="prefix")
    diskspace.free_bytes(drive / "nadare-games" / "Game")


def test_storage_missing_dir_with_owned_record_returns_missing(tmp_path, monkeypatch):
    from nadare.core import storage

    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    game_dir = tmp_path / "unmounted" / "Nadare" / "WuWa"
    (tmp_path / "unmounted").mkdir(exist_ok=True)  # empty mount point (#2360)
    install_dir = game_dir / "install"
    prefix = game_dir / "prefix"

    # With owned_dirs (missing wrapper) and no fstab entry (Flatpak case)
    profile_owned = {
        "backend": "direct-wuwa",
        "install_dir": str(install_dir),
        "prefix": str(prefix),
        "owned_dirs": [str(game_dir)],
    }
    problem = storage.check_profile_storage(
        profile_owned, install_dir=install_dir, prefix=prefix
    )
    assert problem is None  # Ownership alone predates installation.

    # With the record a finished install writes (no fstab, no owned_dirs)
    profile_installed = {
        "backend": "direct-wuwa",
        "install_dir": str(install_dir),
        "prefix": str(prefix),
        "installed_paths": {"install_dir": str(install_dir), "prefix": str(prefix)},
    }
    problem2 = storage.check_profile_storage(
        profile_installed, install_dir=install_dir, prefix=prefix
    )
    assert problem2 is not None
    assert problem2.reason == "missing_folder"
    assert problem2.path == install_dir


def test_playtime_and_predownload_do_not_record_the_install_path(tmp_path, monkeypatch):
    from nadare.core import playtime, storage

    _make_config(tmp_path, monkeypatch)
    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    missing = tmp_path / "gone" / "install"
    (tmp_path / "gone").mkdir(exist_ok=True)  # empty mount point (#2360)

    p1 = storage.check_profile_storage(
        {"install_dir": str(missing), "last_played": "2026-11-01T12:00:00+00:00"},
        install_dir=missing,
    )
    assert p1 is None

    monkeypatch.setattr(playtime, "total", lambda name: 3600.0 if name == "played" else 0.0)
    p2 = storage.check_profile_storage(
        {"install_dir": str(missing)},
        install_dir=missing,
        profile_name="played",
    )
    assert p2 is None

    data_dir = tmp_path / "profile_data"
    data_dir.mkdir()
    (data_dir / "predownload.json").write_text('{"version": "2.0"}', encoding="utf-8")
    p3 = storage.check_profile_storage(
        {"install_dir": str(missing)},
        install_dir=missing,
        profile_name="fresh",
        data_dir=data_dir,
    )
    assert p3 is None


def test_unrecorded_fstab_mountpoint_is_allowed(tmp_path, monkeypatch):
    from nadare.core import storage

    mount = tmp_path / "games_drive"
    mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=deadbeef {mount} ext4 defaults,nofail 0 2\n",
    )
    # Direct empty mount point
    assert storage.check_profile_storage({}, install_dir=mount) is None
    assert storage.check_profile_storage({}, install_dir=mount / "Game") is None


def test_storage_autofs_unmounted_never_calls_scandir(tmp_path, monkeypatch):
    from nadare.core import storage

    mount = tmp_path / "auto_drive"
    mount.mkdir()
    child = mount / "Game" / "install"
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        mountinfo=(
            "22 1 0:20 / / rw,relatime - ext4 /dev/sda1 rw\n"
            f"55 22 0:42 / {mount} rw,relatime - autofs systemd-1 rw\n"
        ),
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("scandir must never be called on an autofs mount point")

    monkeypatch.setattr(os, "scandir", boom)
    profile = {"installed_paths": {"install_dir": str(child)}}
    problem = storage.check_profile_storage(profile, install_dir=child)
    assert problem is not None
    assert problem.reason == "missing_folder"


def test_storage_autofs_with_backing_mount_is_not_flagged(tmp_path, monkeypatch):
    from nadare.core import storage

    mount = tmp_path / "auto_drive"
    install = mount / "Game" / "install"
    install.mkdir(parents=True)
    (install / "game.exe").write_bytes(b"MZ")
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        mountinfo=(
            "22 1 0:20 / / rw,relatime - ext4 /dev/sda1 rw\n"
            f"55 22 0:42 / {mount} rw,relatime - autofs systemd-1 rw\n"
            f"56 55 8:17 / {mount} rw,relatime - ext4 /dev/sdb1 rw\n"
        ),
    )
    assert storage.check_profile_storage({}, install_dir=install) is None


def test_storage_fresh_install_new_empty_dir_is_not_flagged(tmp_path, monkeypatch):
    from nadare.core import storage

    _make_config(tmp_path, monkeypatch)
    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    fresh = tmp_path / "mounted_drive" / "NewGame"
    fresh.mkdir(parents=True)
    # Brand-new profile pointing at a fresh empty folder: never flagged
    assert storage.check_profile_storage({"install_dir": str(fresh)}, install_dir=fresh) is None

    # Brand-new Add Game profile with owned_dirs holding nadare-game.json on a mounted drive
    # before first install (install/ and prefix/ do not exist yet): never flagged
    wrapper = tmp_path / "mounted_drive" / "Nadare" / "WuWa"
    wrapper.mkdir(parents=True)
    (wrapper / "nadare-game.json").write_text('{"kind": "direct-wuwa"}', encoding="utf-8")
    new_install = wrapper / "install"
    new_prefix = wrapper / "prefix"
    new_profile = {
        "backend": "direct-wuwa",
        "install_dir": str(new_install),
        "prefix": str(new_prefix),
        "owned_dirs": [str(wrapper)],
        "owned_paths": {
            "install_dir": str(new_install),
            "prefix": str(new_prefix),
        },
    }
    assert (
        storage.check_profile_storage(
            new_profile, install_dir=new_install, prefix=new_prefix, profile_name="wuwa"
        )
        is None
    )


def test_storage_flatpak_unpermitted_reports_permission_not_unmounted(tmp_path, monkeypatch):
    from nadare.core import flatpakfs, sandbox, storage

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    info = tmp_path / "flatpak-info"
    info.write_text(
        "[Application]\nname=io.github.frostlinuxdev.Nadare\n\n"
        "[Context]\nfilesystems=home;/mnt;/media;/run/media;\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(flatpakfs, "FLATPAK_INFO", info)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab="UUID=1234 /data ext4 defaults 0 2\n",
    )

    target = Path("/data/Games/WuWa")
    problem = storage.check_profile_storage(
        {"install_dir": str(target), "installed_prefix": "/data/Games/prefix"},
        install_dir=target,
    )
    assert problem is not None
    assert problem.reason == "flatpak_permission"
    assert "flatpak override" in problem.message


# ---- 6-7: Backend status() -------------------------------------------------


def test_direct_status_returns_error_when_install_dir_missing_or_empty(tmp_path, monkeypatch):
    from nadare.backends.direct_wuwa import WutheringWavesBackend as WuWaBackend

    cfg = _make_config(tmp_path, monkeypatch)
    # Case (a): missing install_dir with the finished-install record (no fstab needed)
    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    missing_dir = tmp_path / "unmounted" / "WuWa" / "install"
    (tmp_path / "unmounted").mkdir(exist_ok=True)  # empty mount point (#2360)
    prefix_dir = tmp_path / "local_prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)
    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(missing_dir),
        prefix=str(prefix_dir),
        installed_paths={"install_dir": str(missing_dir), "prefix": str(prefix_dir)},
    )
    backend = WuWaBackend(_ctx("wuwa", cfg))
    st_a = backend.status()
    assert st_a.state == "error"
    assert st_a.data.get("storage_missing") is True
    assert st_a.data.get("can_install") is False
    assert str(missing_dir) in st_a.message

    # Case (b): empty mount point listed in fstab
    empty_mount = tmp_path / "empty_mnt"
    empty_mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {empty_mount} ext4 defaults 0 2\n",
    )
    cfg.add_profile(
        "wuwa_empty",
        backend="direct-wuwa",
        install_dir=str(empty_mount),
        installed_paths={"install_dir": str(empty_mount)},
        prefix=str(prefix_dir),
    )
    backend_b = WuWaBackend(_ctx("wuwa_empty", cfg))
    st_b = backend_b.status()
    assert st_b.state == "error"
    assert st_b.data.get("storage_missing") is True
    assert st_b.data.get("can_install") is False
    assert str(empty_mount) in st_b.message


def test_direct_status_returns_error_when_only_prefix_missing(tmp_path, monkeypatch):
    from nadare.backends.direct_wuwa import WutheringWavesBackend as WuWaBackend

    cfg = _make_config(tmp_path, monkeypatch)
    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    install_dir = tmp_path / "mounted_game"
    exe = install_dir / "Wuthering Waves.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    missing_prefix = tmp_path / "unmounted_drive" / "prefix"
    (tmp_path / "unmounted_drive").mkdir(exist_ok=True)  # empty mount point (#2360)

    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(install_dir),
        prefix=str(missing_prefix),
        installed_paths={"install_dir": str(install_dir), "prefix": str(missing_prefix)},
    )
    backend = WuWaBackend(_ctx("wuwa", cfg))
    st = backend.status()
    assert st.state == "error"
    assert st.data.get("storage_missing") is True
    assert str(missing_prefix) in st.message


def test_other_backends_status_returns_error_on_missing_drive(tmp_path, monkeypatch):
    from nadare.backends.czn.backend import CznBackend
    from nadare.backends.native import OsuBackend
    from nadare.backends.script import ScriptBackend
    from nadare.backends.wine import WineBackend

    cfg = _make_config(tmp_path, monkeypatch)
    mount = tmp_path / "unmounted_drive"
    mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=beef {mount} ext4 defaults 0 2\n",
    )

    # Wine backend
    cfg.add_profile(
        "w",
        backend="wine",
        install_dir=str(mount / "WineGame"),
        installed_paths={"install_dir": str(mount / "WineGame")},
        exe_name="game.exe",
    )
    st_wine = WineBackend(_ctx("w", cfg)).status()
    assert st_wine.state == "error" and st_wine.data.get("storage_missing") is True

    # Script backend
    cfg.add_profile(
        "s",
        backend="script",
        install_dir=str(mount / "ScriptGame"),
        installed_paths={"install_dir": str(mount / "ScriptGame")},
        launch_exe="run.sh",
    )
    st_script = ScriptBackend(_ctx("s", cfg)).status()
    assert st_script.state == "error" and st_script.data.get("storage_missing") is True

    # CZN backend
    cfg.add_profile("czn", backend="stove-czn", prefix=str(mount / "CZN" / "prefix"))
    cfg.profiles["czn"]["installed_paths"] = {"prefix": cfg.profiles["czn"]["prefix"]}
    st_czn = CznBackend(_ctx("czn", cfg)).status()
    assert st_czn.state == "error" and st_czn.data.get("storage_missing") is True


    # Native osu backend
    cfg.add_profile("osu", backend="native-osu", install_dir=str(mount / "osu"))
    cfg.profiles["osu"]["installed_paths"] = {"install_dir": cfg.profiles["osu"]["install_dir"]}
    st_osu = OsuBackend(_ctx("osu", cfg)).status()
    assert st_osu.state == "error" and st_osu.data.get("storage_missing") is True


# ---- 8-12: Pre-action guards -----------------------------------------------


def test_repair_refuses_empty_mountpoint_no_download(tmp_path, monkeypatch):
    from nadare.backends.direct_wuwa import WutheringWavesBackend as WuWaBackend

    cfg = _make_config(tmp_path, monkeypatch)
    empty_mount = tmp_path / "empty_mnt"
    empty_mount.mkdir()
    prefix_dir = tmp_path / "prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {empty_mount} ext4 defaults 0 2\n",
    )
    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(empty_mount),
        installed_paths={"install_dir": str(empty_mount)},
        prefix=str(prefix_dir),
    )
    backend = WuWaBackend(_ctx("wuwa", cfg))
    synced = []
    monkeypatch.setattr(backend, "_sync_direct", lambda: synced.append(True))

    with pytest.raises(BackendError) as exc_info:
        backend.repair()
    assert not synced
    assert str(empty_mount) in str(exc_info.value)
    assert list(empty_mount.iterdir()) == []


def test_install_and_ensure_prefix_refuse_missing_drive(tmp_path, monkeypatch):
    from nadare.backends.direct_wuwa import WutheringWavesBackend as WuWaBackend

    cfg = _make_config(tmp_path, monkeypatch)
    mount = tmp_path / "unmounted_mnt"
    mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {mount} ext4 defaults 0 2\n",
    )
    install_dir = mount / "WuWa" / "install"
    prefix_dir = mount / "WuWa" / "prefix"
    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(install_dir),
        prefix=str(prefix_dir),
        installed_paths={"install_dir": str(install_dir), "prefix": str(prefix_dir)},
    )
    backend = WuWaBackend(_ctx("wuwa", cfg))
    synced = []
    monkeypatch.setattr(backend, "_sync_direct", lambda: synced.append(True))

    with pytest.raises(BackendError):
        backend.install()
    assert not synced
    assert not install_dir.exists()
    assert not prefix_dir.exists()
    assert "installed_prefix" not in cfg.profiles["wuwa"]

    with pytest.raises(BackendError):
        backend._ensure_prefix()
    assert not prefix_dir.exists()


def test_launch_refuses_missing_prefix_no_wineboot(tmp_path, monkeypatch):
    from nadare.backends.direct_wuwa import WutheringWavesBackend as WuWaBackend

    cfg = _make_config(tmp_path, monkeypatch)
    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    install_dir = tmp_path / "mounted_game"
    exe = install_dir / "Wuthering Waves.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    missing_prefix = tmp_path / "unmounted" / "prefix"
    (tmp_path / "unmounted").mkdir(exist_ok=True)  # empty mount point (#2360)

    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(install_dir),
        prefix=str(missing_prefix),
        installed_paths={"install_dir": str(install_dir), "prefix": str(missing_prefix)},
    )
    backend = WuWaBackend(_ctx("wuwa", cfg))
    ran_launch = []
    monkeypatch.setattr(backend, "_launch_direct", lambda: ran_launch.append(True) or 0)

    with pytest.raises(BackendError) as exc_info:
        backend.launch()
    assert not ran_launch
    assert not missing_prefix.exists()
    assert str(missing_prefix) in str(exc_info.value)


def test_externalops_refuses_missing_prefix_or_empty_mountpoint(tmp_path, monkeypatch):
    from nadare.core import externalops, externalpatch

    _make_config(tmp_path, monkeypatch)
    empty_mount = tmp_path / "empty_mnt"
    empty_mount.mkdir()
    missing_prefix = tmp_path / "unplugged" / "missing_pfx"
    (tmp_path / "unplugged").mkdir(exist_ok=True)  # empty mount point (#2360)
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {empty_mount} ext4 defaults 0 2\n",
    )

    prepared: list[bool] = []

    class FakeBackend:
        kind = externalpatch.CPDD_EN.kind

        def __init__(self, root: Path, pfx: Path, profile: dict) -> None:
            self._root = root
            self._pfx = pfx
            self.ctx = SimpleNamespace(
                profile=profile, name="ap", cancel=None, emit=lambda _e: None
            )

        def install_dir(self) -> Path:
            return self._root

        def prefix(self) -> Path:
            return self._pfx

        def prepare_prefix(self) -> None:
            prepared.append(True)

    # Case (b): empty mount point
    b1 = FakeBackend(
        empty_mount, tmp_path / "ok_pfx", {"installed_paths": {"install_dir": str(empty_mount)}}
    )
    with pytest.raises(BackendError) as exc1:
        externalops.run(b1, externalpatch.CPDD_EN.id, consent=True)
    assert not prepared
    assert list(empty_mount.iterdir()) == []
    assert str(empty_mount) in str(exc1.value)

    # Case (c): intact install_dir, missing prefix with the finished-install record
    game_dir = tmp_path / "mounted_game"
    game_dir.mkdir()
    (game_dir / "AzurPromilia.exe").write_bytes(b"MZ")
    b2 = FakeBackend(
        game_dir,
        missing_prefix,
        {
            "install_dir": str(game_dir),
            "prefix": str(missing_prefix),
            "installed_paths": {"install_dir": str(game_dir), "prefix": str(missing_prefix)},
        },
    )
    with pytest.raises(BackendError) as exc2:
        externalops.run(b2, externalpatch.CPDD_EN.id, consent=True)
    assert not prepared
    assert not missing_prefix.exists()
    assert str(missing_prefix) in str(exc2.value)


# ---- 13-15: Removal & Diskspace -------------------------------------------


def test_removal_tree_safety_refuses_unmounted_fstab_mountpoint(tmp_path, monkeypatch):
    from nadare.core import removal

    _make_config(tmp_path, monkeypatch)
    mount = tmp_path / "empty_mnt"
    mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {mount} ext4 defaults 0 2\n",
    )
    profiles = {"g": {"install_dir": str(mount), "owned_trees": ["install_dir"]}}
    profiles["g"]["installed_paths"] = {"install_dir": str(mount)}
    safe, reason = removal.tree_safety(profiles, "g", mount)
    assert safe is False
    assert "mount" in reason.lower() or "drive" in reason.lower()


def test_removal_on_missing_drive_keeps_profile(tmp_path, monkeypatch):
    from nadare.core import removal

    cfg = _make_config(tmp_path, monkeypatch)
    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    missing_install = tmp_path / "unmounted" / "WuWa" / "install"
    (tmp_path / "unmounted").mkdir(exist_ok=True)  # empty mount point (#2360)
    mounted_prefix = tmp_path / "mounted_prefix"
    (mounted_prefix / "drive_c").mkdir(parents=True)
    save_file = mounted_prefix / "drive_c" / "save.dat"
    save_file.write_text("my save", encoding="utf-8")

    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(missing_install),
        installed_paths={"install_dir": str(missing_install)},
        prefix=str(mounted_prefix),
        installed_prefix=str(mounted_prefix),
        owned_trees=["install_dir", "prefix"],
        owned_paths={
            "install_dir": str(missing_install),
            "prefix": str(mounted_prefix.resolve()),
        },
    )
    cfg.save()

    res = removal.remove_game(cfg, "wuwa", delete_trees=("prefix", "install_dir"))
    assert res.refused is True
    assert res.profile_kept is True
    assert "wuwa" in cfg.profiles
    assert save_file.is_file()
    assert any(str(missing_install) in w for w in res.warnings)

    # Even a profile-only remove must not silently drop the profile when the drive is missing
    res_only = removal.remove_game(cfg, "wuwa", delete_trees=())
    assert res_only.refused is True
    assert res_only.profile_kept is True
    assert "wuwa" in cfg.profiles


def test_diskspace_check_on_missing_drive_refuses_instead_of_measuring_root(
    tmp_path, monkeypatch
):
    from nadare.core import diskspace

    mount = tmp_path / "unmounted_mnt"
    mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {mount} ext4 defaults 0 2\n",
    )
    target = mount / "Nadare" / "Game" / "install"

    statvfs_calls: list[Path] = []
    real_statvfs = os.statvfs

    def spy_statvfs(p):
        statvfs_calls.append(Path(p))
        return real_statvfs(p)

    monkeypatch.setattr(os, "statvfs", spy_statvfs)

    with pytest.raises(BackendError) as exc_info:
        diskspace.install_space(SimpleNamespace(
            ctx=SimpleNamespace(profile={"installed_paths": {"install_dir": str(target)}}),
            install_dir=lambda: target,
        ))
    assert not statvfs_calls
    assert str(target) in str(exc_info.value)


# ---- 16: CLI & Launch Notice ----------------------------------------------


def test_cli_launch_gives_missing_drive_message_not_install_hint(tmp_path, monkeypatch):
    from nadare import app
    from nadare.backends.winegame import WineGameBackend

    cfg = _make_config(tmp_path, monkeypatch)
    _write_mount_tables(tmp_path, monkeypatch, fstab="")
    missing_dir = tmp_path / "unmounted" / "AK" / "install"
    (tmp_path / "unmounted").mkdir(exist_ok=True)  # empty mount point (#2360)
    missing_pfx = tmp_path / "unmounted" / "AK" / "prefix"
    (tmp_path / "unmounted").mkdir(exist_ok=True)  # empty mount point (#2360)
    cfg.add_profile(
        "ak",
        backend="arknights-yostar",
        launch_mode="official",
        install_dir=str(missing_dir),
        prefix=str(missing_pfx),
        installed_paths={"install_dir": str(missing_dir), "prefix": str(missing_pfx)},
    )
    backend = WineGameBackend(_ctx("ak", cfg))

    with pytest.raises(BackendError) as exc_info:
        app._launch_backend(backend, "ak")
    msg = str(exc_info.value)
    assert "nadare install" not in msg.lower()
    assert str(missing_dir) in msg or str(missing_pfx) in msg


# ---- 17: GUI GameView & Sidebar -------------------------------------------


def test_gui_game_view_storage_missing_blocks_install_and_offers_refresh(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    from nadare.gui.game_view import GameView
    from nadare.gui.sidebar import GameRow

    _app = QApplication.instance() or QApplication([])
    view = GameView()
    view.set_profile(
        "wuwa",
        {"backend": "direct-wuwa", "title": "Wuthering Waves"},
    )
    status = Status(
        state="error",
        message="Folder missing: connect the drive, or Reinstall (/mnt/games/WuWa).",
        data={
            "storage_missing": True,
            "missing_path": "/mnt/games/WuWa",
            "can_install": False,
            "can_update": False,
            "can_repair": False,
            "can_quick_check": False,
        },
    )
    view.set_status(status)

    assert view.badge.text() == "FOLDER MISSING"
    assert view.badge.property("state") == "warn"
    assert view.primary.text() == "REFRESH"
    assert view.primary.isEnabled()
    assert not view.update_btn.isEnabled()
    assert not view.verify.isEnabled()
    assert not view.repair_btn.isEnabled()
    assert not view.quick_check_btn.isEnabled()

    # Clicking REFRESH emits "status" even if a previous op failed
    view._failed_op = "launch"
    emitted: list[str] = []
    view.action_requested.connect(emitted.append)
    view.primary.click()
    assert emitted == ["status"]

    # Sidebar row stays undimmed (game is installed, just on an unmounted drive)
    item = GameRow("wuwa", "Wuthering Waves")
    item.set_state(status)
    assert item.title_label.property("dim") == "false"
    assert item.icon.graphicsEffect() is None


def test_patchops_and_update_and_remake_prefix_refuse_missing_drive(tmp_path, monkeypatch):
    from nadare.backends.direct_wuwa import WutheringWavesBackend as WuWaBackend
    from nadare.core import patchops, patchspecs

    cfg = _make_config(tmp_path, monkeypatch)
    empty_mount = tmp_path / "empty_mnt"
    empty_mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {empty_mount} ext4 defaults 0 2\n",
    )
    prefix_dir = tmp_path / "local_pfx"
    (prefix_dir / "drive_c").mkdir(parents=True)
    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(empty_mount),
        installed_paths={"install_dir": str(empty_mount)},
        prefix=str(prefix_dir),
    )
    backend = WuWaBackend(_ctx("wuwa", cfg))

    # update() refuses with missing-drive message (not BackendNotInstalled)
    with pytest.raises(BackendError) as exc_u:
        backend.update()
    assert str(empty_mount) in str(exc_u.value)

    # remake_prefix() refuses when prefix is on missing drive
    missing_pfx = empty_mount / "prefix"
    cfg.add_profile(
        "wuwa_pfx",
        backend="direct-wuwa",
        install_dir=str(tmp_path / "ok_install"),
        prefix=str(missing_pfx),
        installed_paths={"prefix": str(missing_pfx)},
    )
    (tmp_path / "ok_install").mkdir()
    (tmp_path / "ok_install" / "Wuthering Waves.exe").write_bytes(b"MZ")
    b_pfx = WuWaBackend(_ctx("wuwa_pfx", cfg))
    with pytest.raises(BackendError) as exc_r:
        b_pfx.remake_prefix()
    assert not missing_pfx.exists()
    assert str(missing_pfx) in str(exc_r.value)

    # patchops._root() / remove() refuses on empty mount point
    fake_kind = next(iter(patchspecs.SPECS))
    spec = patchspecs.SPECS[fake_kind][0]
    fake_backend = SimpleNamespace(
        kind=fake_kind,
        install_dir=lambda: empty_mount,
        prefix=lambda: prefix_dir,
        ctx=SimpleNamespace(
            profile={"installed_paths": {"install_dir": str(empty_mount)}}, name="p"
        ),
    )
    with pytest.raises(BackendError) as exc_p:
        patchops.remove(fake_backend, spec.id)
    assert str(empty_mount) in str(exc_p.value)


def test_removal_allow_missing_storage_removes_profile_but_never_mountpoint(
    tmp_path, monkeypatch
):
    from nadare.core import removal

    cfg = _make_config(tmp_path, monkeypatch)
    empty_mount = tmp_path / "empty_mnt"
    empty_mount.mkdir()
    _write_mount_tables(
        tmp_path,
        monkeypatch,
        fstab=f"UUID=abcd {empty_mount} ext4 defaults 0 2\n",
    )
    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(empty_mount),
        installed_paths={"install_dir": str(empty_mount)},
        owned_trees=["install_dir"],
        owned_paths={"install_dir": str(empty_mount.resolve())},
    )
    cfg.save()

    # Default remove refuses and keeps everything
    r1 = removal.remove_game(cfg, "wuwa", delete_trees=())
    assert r1.refused is True and "wuwa" in cfg.profiles

    # Explicit opt-in removes profile only; empty mount point is never deleted
    r2 = removal.remove_game(cfg, "wuwa", delete_trees=(), allow_missing_storage=True)
    assert r2.refused is False
    assert "wuwa" not in cfg.profiles
    assert empty_mount.is_dir()


def test_a_set_up_prefix_is_no_evidence_for_a_missing_game_folder(tmp_path):
    """A first download that failed leaves the prefix but no game folder: not a lost drive."""
    from nadare.core import storage

    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    problem = storage.check_profile_storage(
        {"installed_prefix": str(prefix)},
        install_dir=prefix / "drive_c" / "Game",
        prefix=prefix,
        data_dir=tmp_path / "data",
    )
    assert problem is None


def test_a_moved_wrapper_on_a_mounted_drive_is_not_a_missing_drive(tmp_path):
    """The library folder still has other things in it: the game moved, the drive is there."""
    from nadare.core import storage

    library = tmp_path / "drive" / "Nadare"
    (library / "Other Game").mkdir(parents=True)
    wrapper = library / "Gone Game"
    problem = storage.check_profile_storage(
        {"owned_dirs": [str(wrapper)]},
        install_dir=wrapper / "install",
        data_dir=tmp_path / "data",
    )
    assert problem is None


@pytest.mark.parametrize(
    "layout", ["bazzite-installer", "bazzite-image", "debian13", "ubuntu2604", "nixos2605-live"]
)
def test_home_on_sampled_mounts_2479(tmp_path, monkeypatch, layout):
    """Keep real mount roots/options and relocate just the mount points to a test tree."""
    from nadare.core import storage

    samples = Path(__file__).parent / "fixtures" / "mounts"
    root = tmp_path / "root"

    def table(suffix, column):
        rows = []
        for line in (samples / f"{layout}.{suffix}").read_text().splitlines():
            if not line or line.startswith("#"):
                continue
            fields = line.split()
            if fields[column] != "/":
                fields[column] = str(root / fields[column].lstrip("/"))
            rows.append(" ".join(fields))
        return "\n".join(rows)

    fstab = table("fstab", 1)
    mounts = table("mountinfo", 4)
    _write_mount_tables(tmp_path, monkeypatch, fstab=fstab, mountinfo=mounts)
    if layout.startswith("bazzite"):
        (root / "var/home").mkdir(parents=True)
        (root / "home").symlink_to("var/home")
    home = root / "home/user"
    (home / "empty").mkdir(parents=True)
    (home / "filled").mkdir()
    (home / "filled/file").touch()
    monkeypatch.setenv("HOME", str(home))
    for parent in (home, home.resolve()):
        for folder in ("missing", "empty", "filled"):
            assert storage.check_path(parent / folder, kind="install_dir") is None

    if layout == "debian13":
        drive = root / "mnt/data"
        drive.mkdir(parents=True)
        assert storage.check_path(drive) is None
        # Simulate unplugging just the data drive, leaving its empty mount point.
        unplugged = "\n".join(line for line in mounts.splitlines() if str(drive) not in line)
        _write_mount_tables(tmp_path, monkeypatch, fstab=fstab, mountinfo=unplugged)
        assert storage.check_path(drive) is None
        profile = {"installed_paths": {"install_dir": str(drive)}}
        assert storage.check_profile_storage(profile, install_dir=drive).reason == "missing_folder"


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("sandbox", [False, True])
def test_only_recorded_folders_block_reinstall_2482(tmp_path, monkeypatch, empty, sandbox):
    from nadare.core import storage

    monkeypatch.setenv("HOME", str(tmp_path))
    if sandbox:
        monkeypatch.setenv("FLATPAK_ID", "test.nadare")
    monkeypatch.setattr(storage.flatpakfs, "unreachable_reason", lambda path: None)
    game = tmp_path / "Games" / "Game"
    game.parent.mkdir()
    if empty:
        game.mkdir()
    _write_mount_tables(tmp_path, monkeypatch, fstab=f"UUID=x {game} ext4 defaults 0 2")
    profile = {"owned_paths": {"install_dir": str(game)}}
    assert storage.check_profile_storage(profile, install_dir=game) is None
    profile["installed_paths"] = {"install_dir": str(game)}
    problem = storage.check_profile_storage(profile, install_dir=game)
    assert problem.reason == "missing_folder"
    assert "Folder missing: connect the drive, or Reinstall" in problem.message
    storage.mark_removed_here(profile, game)
    assert storage.check_profile_storage(profile, install_dir=game) is None
    assert not profile.get("installed_paths")
    profile["installed_paths"] = {"install_dir": str(game)}
    assert storage.check_profile_storage(profile, install_dir=game) is not None


def test_removal_checks_recorded_default_folders(tmp_path, monkeypatch):
    from nadare.core import removal

    cfg = _make_config(tmp_path, monkeypatch)
    missing = tmp_path / "Nadare" / "game"
    cfg.add_profile("p", backend="direct-wuwa", installed_paths={"install_dir": str(missing)})
    assert str(missing) in (removal._storage_problem(cfg, "p") or "")
