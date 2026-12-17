# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2517 step 2: paired storage integrity, per-device space, and Sandbox binds."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.backends import direct
from nadare.core import (
    diskspace,
    execmount,
    gamedrive,
    gamesandbox,
    libraries,
    operation_policy,
    pairedstorage,
    paths,
    prefixguard,
    storage,
)
from nadare.core.backends import BackendError
from nadare.core.config import Config
from tests._backend_helpers import make_context


def _paired_fixture(tmp_path: Path, monkeypatch, *, create: bool = True, stamp: bool = True):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    install_home = tmp_path / "ntfs" / "Nadare" / "Silver Palace"
    install_dir = install_home / "install"
    prefix_home = paths.profiles_dir() / "silverpalace"
    prefix_dir = prefix_home / "prefix"
    if create:
        install_dir.mkdir(parents=True, exist_ok=True)
        (install_dir / "SilverPalaceClient.exe").write_bytes(b"game")
        (prefix_dir / "drive_c").mkdir(parents=True, exist_ok=True)
        (prefix_dir / "system.reg").write_text("reg\n", encoding="utf-8")
    pair_id = pairedstorage.new_pair_id()
    layout = pairedstorage.build_layout(
        pair_id=pair_id,
        install_path=install_dir,
        install_folder=install_home,
        install_owned=True,
        prefix_path=prefix_dir,
        prefix_folder=prefix_home,
        prefix_owned=True,
    )
    profile = {
        "backend": "direct-silverpalace",
        "title": "Silver Palace",
        "install_dir": str(install_dir),
        "prefix": str(prefix_dir),
        "owned_trees": ["install_dir", "prefix"],
        "owned_paths": {
            "install_dir": str(install_dir.resolve()),
            "prefix": str(prefix_dir.resolve()),
        },
        "owned_dirs": [str(install_home), str(prefix_home)],
        pairedstorage.LAYOUT_KEY: layout,
    }
    if create:
        profile[storage.INSTALLED_PATHS_KEY] = {
            "install_dir": str(install_dir),
            "prefix": str(prefix_dir),
        }
        if stamp:
            pairedstorage.stamp_present_halves(profile)
    return profile, install_home, install_dir, prefix_home, prefix_dir


def test_paired_storage_healthy_passes(tmp_path, monkeypatch):
    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is None


@pytest.mark.parametrize("which", ["install", "prefix"])
@pytest.mark.parametrize("mode", ["missing", "empty"])
def test_paired_storage_requires_both_halves_missing_or_empty(tmp_path, monkeypatch, which, mode):
    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    target = install_dir if which == "install" else prefix_dir
    for child in list(target.iterdir()):
        if child.is_dir():
            for sub in child.rglob("*"):
                if sub.is_file():
                    sub.unlink()
            child.rmdir()
        else:
            child.unlink()
    if mode == "missing":
        target.rmdir()

    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is not None
    assert problem.reason == "missing_folder"
    assert problem.kind == ("install_dir" if which == "install" else "prefix")

    # Even without installed_paths, a paired profile with one present half and one missing/empty
    # half must refuse writes and deletes.
    profile_no_rec = {k: v for k, v in profile.items() if k != storage.INSTALLED_PATHS_KEY}
    problem2 = storage.check_profile_storage(
        profile_no_rec, install_dir=install_dir, prefix=prefix_dir
    )
    assert problem2 is not None
    assert problem2.reason == "missing_folder"


@pytest.mark.parametrize("which", ["install", "prefix"])
def test_paired_storage_rejects_inaccessible_half(tmp_path, monkeypatch, which):
    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    target = install_dir if which == "install" else prefix_dir
    real_access = os.access
    monkeypatch.setattr(
        os,
        "access",
        lambda p, mode, **kw: False if Path(p) == target else real_access(p, mode, **kw),
    )
    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is not None
    assert problem.reason == "inaccessible"
    assert problem.kind == ("install_dir" if which == "install" else "prefix")


@pytest.mark.parametrize("which", ["install", "prefix"])
@pytest.mark.parametrize("level", ["tree", "wrapper"])
def test_paired_storage_rejects_linked_half(tmp_path, monkeypatch, which, level):
    profile, ih, install_dir, ph, prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    if level == "tree":
        target = install_dir if which == "install" else prefix_dir
        target.rename(tmp_path / "moved_aside")
        os.symlink(decoy, target)
    else:
        wrapper = ih if which == "install" else ph
        wrapper.rename(tmp_path / "wrapper_aside")
        os.symlink(tmp_path / "wrapper_aside", wrapper)
    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is not None
    assert problem.reason == "linked_folder"
    assert problem.kind == ("install_dir" if which == "install" else "prefix")


def test_unstamped_half_rejects_redirected_library_parent(tmp_path, monkeypatch):
    profile, wrapper, install, _ph, _prefix = _paired_fixture(tmp_path, monkeypatch, stamp=False)
    library = wrapper.parent
    library.rename(tmp_path / "original")
    library.symlink_to(tmp_path / "foreign", target_is_directory=True)
    (tmp_path / "foreign").mkdir()
    install.mkdir(parents=True)
    (install / "foreign.bin").write_bytes(b"other")
    problem = storage.check_profile_storage(profile)
    assert problem is not None and problem.reason == "linked_folder"


def test_reinstall_mark_cannot_hide_later_proven_install(tmp_path, monkeypatch):
    profile, _ih, install, _ph, _prefix = _paired_fixture(tmp_path, monkeypatch)
    # #2517 The drive returned between the missing-folder warning and confirmation.
    storage.mark_removed_here(profile, install)
    shutil.rmtree(install)
    problem = storage.check_profile_storage(profile)
    assert problem is not None and problem.reason == "missing_folder"


def test_finished_reinstall_saves_proof_and_clears_override_together(tmp_path, monkeypatch):
    profile, _ih, install, _ph, _prefix = _paired_fixture(tmp_path, monkeypatch)
    shutil.rmtree(install)
    storage.mark_removed_here(profile, install)
    ctx = make_context(tmp_path, "direct-silverpalace", profile)
    ctx.config.save()
    install.mkdir()
    (install / "SilverPalaceClient.exe").write_bytes(b"new game")
    backend = direct.SilverPalaceBackend(ctx)
    save = ctx.config.save

    class Interrupted(BaseException):
        pass

    # #2517 Crash after publishing the first config write of the finished sync.
    def stop_after_save():
        save()
        raise Interrupted

    monkeypatch.setattr(ctx.config, "save", stop_after_save)
    with pytest.raises(Interrupted):
        backend._record_synced_version(SimpleNamespace(version="1", game_tag="silverpalace"))
    saved = Config.load(ctx.config.path).profiles[ctx.name]
    assert saved[storage.INSTALLED_PATHS_KEY]["install_dir"] == str(install)
    assert not saved.get(storage.REMOVED_HERE_KEY)
    assert pairedstorage.verify_half_proof(pairedstorage.active_layout(saved).install)
    shutil.rmtree(install)
    assert storage.check_profile_storage(saved).reason == "missing_folder"


def test_paired_storage_detects_swapped_halves(tmp_path, monkeypatch):
    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    # Swap the two stamped directories on disk.
    temp = tmp_path / "swap_tmp"
    install_dir.rename(temp)
    prefix_dir.rename(install_dir)
    temp.rename(prefix_dir)

    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is not None
    assert problem.reason == "swapped_folder"


def test_paired_storage_detects_same_or_nested_halves(tmp_path, monkeypatch):
    profile, _ih, install_dir, _ph, _prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    # Point both halves at the same path.
    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=install_dir)
    assert problem is not None
    assert problem.reason == "swapped_folder"


@pytest.mark.parametrize("which", ["install", "prefix"])
def test_paired_storage_detects_externally_replaced_folder(tmp_path, monkeypatch, which):
    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    target = install_dir if which == "install" else prefix_dir
    replacement = tmp_path / "external_replacement"
    replacement.mkdir()
    (replacement / "other.txt").write_text("surprise", encoding="utf-8")
    target.rename(tmp_path / "original_aside")
    replacement.rename(target)

    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is not None
    assert problem.reason == "replaced_folder"
    assert problem.kind == ("install_dir" if which == "install" else "prefix")


def test_paired_storage_detects_manifest_pair_id_mismatch(tmp_path, monkeypatch):
    profile, ih, install_dir, _ph, prefix_dir = _paired_fixture(
        tmp_path, monkeypatch, stamp=False
    )
    (ih / libraries.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": 2,
                "backend": "direct-silverpalace",
                "title": "Silver Palace",
                "role": "install",
                "pair_id": pairedstorage.new_pair_id(),  # different game's pair_id
                "install": "install",
                "made_by_nadare": ["install"],
            }
        ),
        encoding="utf-8",
    )
    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is not None
    assert problem.reason == "replaced_folder"
    assert problem.kind == "install_dir"


def test_paired_storage_allows_fresh_not_installed_when_drives_present_blocks_when_unmounted(
    tmp_path, monkeypatch
):
    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(
        tmp_path, monkeypatch, create=False, stamp=False
    )
    (tmp_path / "ntfs").mkdir(parents=True, exist_ok=True)
    paths.profiles_dir().mkdir(parents=True, exist_ok=True)
    # Neither half exists yet, both parents exist and look mounted -> allowed for initial install.
    monkeypatch.setattr(storage, "_drive_looks_gone", lambda p: False)
    problem0 = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem0 is None

    # Now simulate the NTFS drive being unmounted before initial install.
    monkeypatch.setattr(
        storage,
        "_drive_looks_gone",
        lambda p: Path(p) == install_dir,
    )
    problem = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert problem is not None
    assert problem.reason == "missing_folder"
    assert problem.kind == "install_dir"


def test_free_space_checked_per_device_for_paired_storage(tmp_path, monkeypatch):
    install_dir = tmp_path / "ntfs" / "install"
    prefix_dir = tmp_path / "linux" / "prefix"
    install_dir.mkdir(parents=True)
    prefix_dir.mkdir(parents=True)

    # Distinct devices: install has 50 GiB free, prefix has only 100 MiB free.
    monkeypatch.setattr(
        diskspace, "_device", lambda p: 101 if Path(p).is_relative_to(tmp_path / "ntfs") else 202
    )
    monkeypatch.setattr(
        diskspace,
        "free_bytes",
        lambda p: 50 * 1024**3 if Path(p).is_relative_to(tmp_path / "ntfs") else 100 * 1024**2,
    )
    monkeypatch.setattr(
        diskspace,
        "mount_point",
        lambda p: "/mnt/ntfs" if Path(p).is_relative_to(tmp_path / "ntfs") else "/home",
    )

    with pytest.raises(BackendError, match="/home") as exc:
        diskspace.check_paired_space(install_dir, 10 * 1024**3, prefix_dir, 1 * 1024**3)
    assert exc.value.code == 4

    # Reverse: plenty on prefix, too little on install.
    monkeypatch.setattr(
        diskspace,
        "free_bytes",
        lambda p: 1 * 1024**3 if Path(p).is_relative_to(tmp_path / "ntfs") else 50 * 1024**3,
    )
    with pytest.raises(BackendError, match="/mnt/ntfs") as exc2:
        diskspace.check_paired_space(install_dir, 10 * 1024**3, prefix_dir, 1 * 1024**3)
    assert exc2.value.code == 4

    # Same device: combined need must fit even if each half alone fits.
    monkeypatch.setattr(diskspace, "_device", lambda p: 303)
    monkeypatch.setattr(diskspace, "free_bytes", lambda p: 11 * 1024**3)
    with pytest.raises(BackendError) as exc3:
        diskspace.check_paired_space(install_dir, 10 * 1024**3, prefix_dir, 2 * 1024**3)
    assert exc3.value.code == 4

    # Enough space on both separate devices passes.
    monkeypatch.setattr(
        diskspace, "_device", lambda p: 101 if Path(p).is_relative_to(tmp_path / "ntfs") else 202
    )
    monkeypatch.setattr(diskspace, "free_bytes", lambda p: 50 * 1024**3)
    diskspace.check_paired_space(install_dir, 10 * 1024**3, prefix_dir, 1 * 1024**3)


def test_install_space_and_reservation_cover_both_devices_for_paired_backend(tmp_path, monkeypatch):
    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(
        tmp_path, monkeypatch, create=False, stamp=False
    )
    (tmp_path / "ntfs").mkdir(parents=True, exist_ok=True)
    paths.profiles_dir().mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "_drive_looks_gone", lambda p: False)
    monkeypatch.setattr(execmount, "guard_install", lambda b: None)

    ctx = make_context(tmp_path, "direct-silverpalace", profile)
    backend = direct.SilverPalaceBackend(ctx)
    monkeypatch.setattr(diskspace, "install_estimate", lambda b: 10 * 1024**3)
    monkeypatch.setattr(
        diskspace, "_device", lambda p: 101 if Path(p).is_relative_to(tmp_path / "ntfs") else 202
    )
    monkeypatch.setattr(
        diskspace,
        "free_bytes",
        lambda p: 50 * 1024**3 if Path(p).is_relative_to(tmp_path / "ntfs") else 100 * 1024**2,
    )
    monkeypatch.setattr(
        diskspace,
        "mount_point",
        lambda p: "/mnt/ntfs" if Path(p).is_relative_to(tmp_path / "ntfs") else "/home",
    )

    with pytest.raises(BackendError, match="/home"):
        diskspace.install_space(backend)

    # With plenty on both devices, reserve_install_space reserves on both devices and releases both.
    monkeypatch.setattr(diskspace, "free_bytes", lambda p: 50 * 1024**3)
    res = operation_policy.reserve_install_space(backend, "silverpalace")
    assert res is not None
    try:
        assert (101, "silverpalace") in diskspace._PROMISES
        assert (202, "silverpalace") in diskspace._PROMISES
    finally:
        res.release()
    assert (101, "silverpalace") not in diskspace._PROMISES
    assert (202, "silverpalace") not in diskspace._PROMISES


def test_absent_or_unsuitable_default_library_falls_back_or_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    default = libraries.default_root()
    default.mkdir(parents=True)

    linux_lib = tmp_path / "linux_games"
    linux_lib.mkdir()
    ntfs_lib = tmp_path / "ntfs_games"
    ntfs_lib.mkdir()

    # Make default library too small for a prefix.
    monkeypatch.setattr(
        diskspace,
        "free_bytes",
        lambda p: 100 * 1024**2 if Path(p).is_relative_to(default) else 20 * 1024**3,
    )
    assert pairedstorage.check_prefix_library(default, is_default=True) is not None
    assert pairedstorage.suggest_prefix_library(cfg) is None

    # Add a suitable Linux library -> suggest_prefix_library picks it.
    libraries.add_library(cfg, linux_lib)
    suggestion = pairedstorage.suggest_prefix_library(cfg)
    assert suggestion == (linux_lib.resolve(), False)

    # Make NTFS fail prefix checks: suggest_prefix_library must NEVER pick NTFS.
    monkeypatch.setattr(
        prefixguard,
        "destination_problem",
        lambda p, **kw: "cannot create c:" if Path(p).is_relative_to(ntfs_lib) else None,
    )
    cfg2 = Config.load(tmp_path / "config2.json")
    libraries.add_library(cfg2, ntfs_lib, allow_game_files_only=True)
    assert pairedstorage.suggest_prefix_library(cfg2) is None


def test_sandbox_binds_both_split_paths_without_exposing_parent_libraries(tmp_path, monkeypatch):
    home = tmp_path / "home"
    prefix_home = home / ".local" / "share" / "nadare" / "profiles" / "silverpalace"
    prefix = prefix_home / "prefix"
    (prefix / "drive_c").mkdir(parents=True)

    fake_mnt = tmp_path / "mnt"
    ntfs_root = fake_mnt / "ntfs"
    install_dir = ntfs_root / "Nadare" / "Silver Palace" / "install"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"exe")

    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(fake_mnt),))
    cmd, _env = gamesandbox.wrap(
        ["/usr/bin/true"],
        {"HOME": str(home)},
        prefix=prefix,
        install_dir=install_dir,
        home=home,
        bwrap="/usr/bin/bwrap",
    )

    def bound_targets(argv: list[str]) -> set[str]:
        out: set[str] = set()
        for idx, token in enumerate(argv):
            if token == "--bind" and idx + 2 < len(argv):
                out.add(argv[idx + 2])
        return out

    binds = bound_targets(cmd)
    assert str(prefix.resolve()) in binds
    assert str(install_dir.resolve()) in binds
    # Neither parent library nor profiles root is bound into the sandbox.
    assert str(ntfs_root.resolve()) not in binds
    assert str((ntfs_root / "Nadare").resolve()) not in binds
    assert str(prefix_home.parent.resolve()) not in binds

    # Flatpak --sandbox exposes both real paths and neither parent library.
    env_dir = tmp_path / "envdir"
    env_dir.mkdir()
    fp_cmd, _fp_env = gamesandbox.wrap_flatpak(
        ["/usr/bin/true"],
        {"HOME": str(home)},
        prefix=prefix,
        install_dir=install_dir,
        home=home,
        env_dir=env_dir,
    )
    assert f"--sandbox-expose-path={prefix.resolve()}" in fp_cmd
    assert f"--sandbox-expose-path={install_dir.resolve()}" in fp_cmd
    assert f"--sandbox-expose-path={ntfs_root.resolve()}" not in fp_cmd
    assert f"--sandbox-expose-path={prefix_home.parent.resolve()}" not in fp_cmd

    # gamedrive maps the separate install_dir via dosdevices inside the Linux prefix.
    (prefix / "dosdevices").mkdir()
    letter = gamedrive.ensure(prefix, install_dir, "d", exe="SilverPalaceClient.exe")
    assert letter == "d"
    assert (prefix / "dosdevices" / "d:").resolve() == install_dir.resolve()

    # Exercise the real paired backend's _secure_wrap() and SandboxScratch.create() (#2517 A-25).
    from nadare.backends import direct
    from nadare.core import sandbox as sandbox_mod
    from tests._backend_helpers import make_context

    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    layout = pairedstorage.build_layout(
        install_path=install_dir,
        install_folder=install_dir.parent,
        install_owned=True,
        prefix_path=prefix,
        prefix_folder=prefix_home,
        prefix_owned=True,
    )
    profile = {
        "backend": "direct-silverpalace",
        "title": "Silver Palace",
        "install_dir": str(install_dir),
        "prefix": str(prefix),
        "secure_mode": True,
        pairedstorage.LAYOUT_KEY: layout,
    }
    ctx = make_context(tmp_path, "direct-silverpalace", profile)
    backend = direct.SilverPalaceBackend(ctx)
    monkeypatch.setattr(
        backend,
        "_sandbox_check",
        lambda _s: gamesandbox.Located(binary="/usr/bin/bwrap", found=True),
    )
    monkeypatch.setattr(sandbox_mod, "in_flatpak", lambda: False)
    wrapped_cmd, _wrapped_env = backend._secure_wrap(
        ["/usr/bin/true"], {"HOME": str(home)}, links=False
    )
    try:
        wrapped_binds = bound_targets(wrapped_cmd)
        assert str(prefix.resolve()) in wrapped_binds
        assert str(install_dir.resolve()) in wrapped_binds
        assert str(ntfs_root.resolve()) not in wrapped_binds
    finally:
        if getattr(backend, "_sandbox_scratch", None) is not None:
            backend._sandbox_scratch.cleanup()

    # Also exercise the Flatpak path through _secure_wrap()!
    monkeypatch.setattr(sandbox_mod, "in_flatpak", lambda: True)
    monkeypatch.setattr(gamesandbox, "_flatpak_spawn", lambda: "/usr/bin/flatpak-spawn")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(env_dir))
    fp_wrapped_cmd, _fp_wrapped_env = backend._secure_wrap(
        ["/usr/bin/true"], {"HOME": str(home)}, links=False
    )
    assert f"--sandbox-expose-path={prefix.resolve()}" in fp_wrapped_cmd
    assert f"--sandbox-expose-path={install_dir.resolve()}" in fp_wrapped_cmd
    assert f"--sandbox-expose-path={ntfs_root.resolve()}" not in fp_wrapped_cmd

    # A symlinked split half must be caught by storage check before sandboxed launch!
    real_target = tmp_path / "symlink_install_target"
    real_target.mkdir()
    install_dir.rename(tmp_path / "orig_install_for_link")
    os.symlink(real_target, install_dir)
    sym_prob = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix)
    assert sym_prob is not None and sym_prob.reason == "linked_folder"
    install_dir.unlink()
    (tmp_path / "orig_install_for_link").rename(install_dir)

    scratch = gamesandbox.SandboxScratch.create(
        home=home, prefix=prefix, install_dir=install_dir
    )
    try:
        locations = [scratch.home_dir, scratch.mount_dirs[str(fake_mnt.resolve())]]
        for folder in locations:
            assert folder is not None and folder.is_dir()
            assert not folder.is_relative_to(install_dir) and not folder.is_relative_to(prefix)
            assert not install_dir.is_relative_to(folder) and not prefix.is_relative_to(folder)
    finally:
        scratch.cleanup()
    assert all(not folder.exists() for folder in locations)


def test_storage_pair_proof_survives_ntfs_remount_st_dev_change(tmp_path, monkeypatch):
    from nadare.core import folderproof

    profile, _ih, install_dir, _ph, prefix_dir = _paired_fixture(tmp_path, monkeypatch)
    assert storage.check_profile_storage(
        profile, install_dir=install_dir, prefix=prefix_dir
    ) is None

    # Simulate ntfs-3g/fuseblk remount where st_dev changes while st_ino and token stay intact.
    real_fstat = os.fstat

    def shifted_dev(fd: int):
        st = real_fstat(fd)
        return os.stat_result(
            (
                st.st_mode,
                st.st_ino,
                st.st_dev + 4242,
                st.st_nlink,
                st.st_uid,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    monkeypatch.setattr(folderproof.os, "fstat", shifted_dev)
    assert storage.check_profile_storage(
        profile, install_dir=install_dir, prefix=prefix_dir
    ) is None


def test_storage_per_half_evidence_cancelled_install_reused_ntfs_and_reinstall(
    tmp_path, monkeypatch
):
    # 1. Fresh paired install cancelled after prefix created, before install_dir has files.
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    ntfs_root = tmp_path / "ntfs"
    ntfs_root.mkdir()
    (ntfs_root / "other_file.txt").write_text("mounted", encoding="utf-8")
    # ntfs_root stands for the mounted drive; without this the result depends on whether the
    # host's /tmp is itself a mount (it is not on CI).
    real_mounts = storage._real_mounts
    monkeypatch.setattr(
        storage, "_real_mounts", lambda: (real_mounts() or frozenset()) | {str(ntfs_root)}
    )
    install_home = ntfs_root / "Nadare" / "Silver Palace"
    install_dir = install_home / "install"
    install_home.mkdir(parents=True)
    prefix_home = paths.profiles_dir() / "silverpalace"
    prefix_dir = prefix_home / "prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)

    layout = pairedstorage.build_layout(
        install_path=install_dir,
        install_folder=install_home,
        install_owned=True,
        prefix_path=prefix_dir,
        prefix_folder=prefix_home,
        prefix_owned=True,
    )
    profile: dict = {
        "backend": "direct-silverpalace",
        "title": "Silver Palace",
        "install_dir": str(install_dir),
        "prefix": str(prefix_dir),
        "owned_trees": ["install_dir", "prefix"],
        "owned_paths": {
            "install_dir": str(install_dir.resolve()),
            "prefix": str(prefix_dir.resolve()),
        },
        "owned_dirs": [str(install_home), str(prefix_home)],
        pairedstorage.LAYOUT_KEY: layout,
    }
    assert (
        storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir) is None
    )

    # 2. Split Add Game reusing existing NTFS install folder before prefix exists.
    shutil.rmtree(prefix_dir)
    install_dir.mkdir()
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"exe")
    assert (
        storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir) is None
    )

    # 3. Installed + stamped -> delete install_dir -> missing_folder -> mark_removed_here -> OK!
    (prefix_dir / "drive_c").mkdir(parents=True)
    profile[storage.INSTALLED_PATHS_KEY] = {
        "install_dir": str(install_dir),
        "prefix": str(prefix_dir),
    }
    assert pairedstorage.stamp_present_halves(profile) is True
    shutil.rmtree(install_dir)
    prob = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert prob is not None and prob.reason == "missing_folder"

    storage.mark_removed_here(profile, install_dir)
    assert "proof" not in profile[pairedstorage.LAYOUT_KEY]["halves"]["install"]
    assert (
        storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir) is None
    )
    # Also honour REMOVED_HERE_KEY even if installed_paths still names the deleted half.
    with_legacy_record = {
        **profile,
        storage.INSTALLED_PATHS_KEY: {
            "install_dir": str(install_dir),
            "prefix": str(prefix_dir),
        },
    }
    assert (
        storage.check_profile_storage(
            with_legacy_record, install_dir=install_dir, prefix=prefix_dir
        )
        is None
    )

    # Unplugged drive (empty mount point) must STILL be refused even after mark_removed_here.
    monkeypatch.setattr(storage, "_drive_looks_gone", lambda p: p == install_dir)
    gone = storage.check_profile_storage(profile, install_dir=install_dir, prefix=prefix_dir)
    assert gone is not None and gone.reason == "missing_folder"


def test_flatpakmove_refuses_paired_journal_and_lists_both_unreachable_halves(
    tmp_path, monkeypatch
):
    from nadare.core import flatpakmove, pairedmove
    from nadare.core import sandbox as sandbox_mod

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_conf"))
    cfg = Config.load(tmp_path / "xdg_conf" / "nadare" / "config.json")
    cfg.add_profile(
        "silverpalace",
        backend="direct-silverpalace",
        title="Silver Palace",
        install_dir="/srv/ntfs/SilverPalace/install",
        prefix="/opt/linux-games/SilverPalace/prefix",
    )
    cfg.profiles["silverpalace"][pairedmove.JOURNAL_KEY] = {"phase": "moving", "steps": []}

    monkeypatch.setattr(sandbox_mod, "in_flatpak", lambda: False)
    monkeypatch.setattr(flatpakmove, "installed", lambda _run=None: True)
    monkeypatch.setattr(flatpakmove, "_flatpak_running", lambda _run=None: False)
    monkeypatch.setattr(flatpakmove, "_running_games", lambda _c, _p=None: [])
    reason = flatpakmove.refusal(cfg, home=home)
    assert reason is not None and "paired" in reason.lower()
    # #2517 Recovery keeps a damaged journal, including an empty object.
    cfg.profiles["silverpalace"][pairedmove.JOURNAL_KEY] = {}
    reason = flatpakmove.refusal(cfg, home=home)
    assert reason is not None and "paired" in reason.lower()

    notes = flatpakmove._unreachable(cfg.data, home)
    assert len(notes) == 2
    assert any("/srv/ntfs/SilverPalace/install" in n for n in notes)
    assert any("/opt/linux-games/SilverPalace/prefix" in n for n in notes)


@pytest.mark.parametrize("bad_proof", [None, {}, {"id": [1]}])
def test_damaged_proof_blocks_writes_to_a_substituted_folder(tmp_path, monkeypatch, bad_proof):
    profile, _, install, *_ = _paired_fixture(tmp_path, monkeypatch)
    profile[pairedstorage.LAYOUT_KEY]["halves"]["install"]["proof"] = bad_proof
    install.rename(tmp_path / "original")
    install.mkdir()
    (install / "unrelated").write_bytes(b"other")
    problem = storage.check_profile_storage(profile)
    assert problem is not None and problem.reason == "replaced_folder"
