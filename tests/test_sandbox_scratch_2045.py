# SPDX-License-Identifier: GPL-3.0-or-later
"""#2045: Sandbox hides home and drives with per-run disk-backed empty folders, not tmpfs."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context, write_exe
from _parts_patch import patch_everywhere

from nadare.backends import arknights as ak
from nadare.backends import azurpromilia, launcher
from nadare.backends import winegame as wg
from nadare.backends.launcher import NikkeBackend
from nadare.backends.winegame import WineGameBackend
from nadare.core import fstype, gamesandbox, linkrelay, paths, sevenzip
from nadare.core.sandboxed import SandboxMixin


def _flags(argv: list[str]) -> list[str]:
    return argv[1 : argv.index("--")]


def _pairs(flags: list[str], name: str) -> list[tuple[str, str]]:
    return [(flags[i + 1], flags[i + 2]) for i, f in enumerate(flags) if f == name]


def _tmpfs_targets(flags: list[str]) -> list[str]:
    return [flags[i + 1] for i, f in enumerate(flags) if f == "--tmpfs"]


def _bind_index(flags: list[str], flag: str, dest: str) -> int:
    for i, part in enumerate(flags):
        if part == flag and i + 2 < len(flags) and flags[i + 2] == dest:
            return i
    raise AssertionError(f"{flag} ... {dest!r} not found in {flags}")


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    prefix = home / ".local/share/nadare/profiles/g/prefix"
    install_dir = home / ".local/share/nadare/profiles/g/install"
    runner = home / ".local/share/nadare/runners/GE-Proton"
    umu_root = home / ".local/share/umu"
    runtime_dir = tmp_path / "run" / "user" / "1000"
    for d in (prefix, install_dir, runner, umu_root / "steamrt3" / "var", runtime_dir / "pulse"):
        d.mkdir(parents=True, exist_ok=True)
    (umu_root / "steamrt3" / "_v2-entry-point").write_text("#!/bin/sh\n")
    (umu_root / "steamrt3" / "tool").write_text("x")
    (runtime_dir / "wayland-0").touch()
    xauth = home / ".Xauthority"
    xauth.write_text("cookie")
    ro_file = home / "Downloads" / "setup.exe"
    ro_file.parent.mkdir(parents=True, exist_ok=True)
    ro_file.write_bytes(b"MZ")
    pipe = tmp_path / "relay" / "pipe"
    pipe.parent.mkdir(parents=True, exist_ok=True)
    pipe.touch()

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local/state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    env = {
        "HOME": str(home),
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XAUTHORITY": str(xauth),
        "DISPLAY": ":0",
        "WINEPREFIX": str(prefix),
    }
    return {
        "home": home,
        "prefix": prefix,
        "install_dir": install_dir,
        "runner": runner,
        "umu_root": umu_root,
        "runtime": runtime_dir,
        "xauth": xauth,
        "ro_file": ro_file,
        "pipe": pipe,
        "env": env,
    }


# ---- wrap() flags and ordering -------------------------------------------------------------
def test_wrap_uses_bind_for_home_and_hidden_mounts_when_scratch_exists(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_mnt = tmp_path / "mnt"
    fake_media = tmp_path / "media"
    fake_mnt.mkdir()
    fake_media.mkdir()
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(fake_mnt), str(fake_media)))

    scratch = gamesandbox.SandboxScratch.create(
        home=layout["home"],
        prefix=layout["prefix"],
        install_dir=layout["install_dir"],
    )
    try:
        assert scratch.home_dir is not None and scratch.home_dir.is_dir()
        assert (scratch.home_dir.parent.stat().st_mode & 0o777) == 0o700
        assert (scratch.home_dir.stat().st_mode & 0o777) == 0o700
        assert scratch.home_dir.parent.name.startswith(f"run-{os.getpid()}-")

        argv, _env = gamesandbox.wrap(
            ["umu-run", "game.exe"],
            layout["env"],
            prefix=layout["prefix"],
            install_dir=layout["install_dir"],
            runner_dir=layout["runner"],
            home=layout["home"],
            scratch_home=scratch.home_dir,
            scratch_mounts=scratch.mount_dirs,
        )
        flags = _flags(argv)
        binds = _pairs(flags, "--bind")
        tmpfs = _tmpfs_targets(flags)

        real_home = str(layout["home"].resolve())
        assert (str(scratch.home_dir), real_home) in binds
        assert real_home not in tmpfs

        for target in (str(fake_mnt.resolve()), str(fake_media.resolve())):
            assert target in scratch.mount_dirs
            assert (str(scratch.mount_dirs[target]), target) in binds
            assert target not in tmpfs

        # /tmp and XDG_RUNTIME_DIR remain tmpfs.
        assert "/tmp" in tmpfs
        assert str(layout["runtime"].resolve()) in tmpfs
    finally:
        scratch.cleanup()


def test_wrap_keeps_all_bind_backs_after_scratch_binds_in_order(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_mnt = tmp_path / "mnt"
    fake_mnt.mkdir()
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(fake_mnt),))

    # Symlink alias under home pointing to a folder on fake_mnt.
    real_install = fake_mnt / "disk" / "Game" / "install"
    real_install.mkdir(parents=True)
    alias_install = layout["home"] / "Games" / "Game" / "install"
    alias_install.parent.mkdir(parents=True)
    alias_install.symlink_to(real_install, target_is_directory=True)

    scratch = gamesandbox.SandboxScratch.create(
        home=layout["home"],
        prefix=layout["prefix"],
        install_dir=alias_install,
        bound_paths=(layout["runner"], layout["ro_file"]),
    )
    try:
        argv, env = gamesandbox.wrap(
            ["umu-run", "game.exe"],
            layout["env"],
            prefix=layout["prefix"],
            install_dir=alias_install,
            runner_dir=layout["runner"],
            home=layout["home"],
            link_pipe=layout["pipe"],
            read_only=(layout["ro_file"],),
            scratch_home=scratch.home_dir,
            scratch_mounts=scratch.mount_dirs,
        )
        flags = _flags(argv)
        binds = _pairs(flags, "--bind")
        ro_binds = _pairs(flags, "--ro-bind")

        real_home = str(layout["home"].resolve())
        home_idx = _bind_index(flags, "--bind", real_home)
        mnt_idx = _bind_index(flags, "--bind", str(fake_mnt.resolve()))
        scratch_end = max(home_idx, mnt_idx)

        prefix_str = str(layout["prefix"].resolve())
        install_str = str(real_install.resolve())
        runner_str = str(layout["runner"].resolve())
        umu_str = str(layout["umu_root"].resolve())
        umu_lock_str = str((layout["umu_root"] / "umu.lock").resolve())
        umu_rt_str = str((layout["umu_root"] / "steamrt3").resolve())
        cache_str = str(Path(env["XDG_CACHE_HOME"]).resolve())
        pipe_dest = str(layout["home"].resolve() / linkrelay.PIPE_RELATIVE)
        xauth_str = str(layout["xauth"].resolve())
        ro_str = str(layout["ro_file"].resolve())

        assert (prefix_str, prefix_str) in binds
        assert (install_str, install_str) in binds
        assert (install_str, str(alias_install)) in binds
        assert (runner_str, runner_str) in ro_binds
        assert (umu_str, umu_str) in ro_binds
        assert (umu_lock_str, umu_lock_str) in binds
        assert (umu_rt_str, umu_rt_str) in binds
        assert (cache_str, cache_str) in binds
        assert (str(layout["pipe"]), pipe_dest) in binds
        assert (xauth_str, xauth_str) in ro_binds
        assert (ro_str, ro_str) in ro_binds

        # Every bind-back comes strictly after the scratch masks, and in the existing order.
        order = [
            _bind_index(flags, "--bind", prefix_str),
            _bind_index(flags, "--bind", install_str),
            _bind_index(flags, "--ro-bind", runner_str),
            _bind_index(flags, "--bind", str(alias_install)),
            _bind_index(flags, "--ro-bind", umu_str),
            _bind_index(flags, "--bind", umu_lock_str),
            _bind_index(flags, "--bind", umu_rt_str),
            _bind_index(flags, "--bind", cache_str),
            _bind_index(flags, "--bind", pipe_dest),
            _bind_index(flags, "--ro-bind", xauth_str),
            _bind_index(flags, "--ro-bind", ro_str),
        ]
        assert order[0] > scratch_end
        assert order == sorted(order)
    finally:
        scratch.cleanup()


def _refuse_mkdir_under(monkeypatch: pytest.MonkeyPatch, *roots: Path) -> None:
    """mkdir below ``roots`` fails as an unwritable folder would, also for root (CI runs as
    root, where a 0o500 mode does not stop it)."""
    real = Path.mkdir
    blocked = [r.resolve() for r in roots]

    def mkdir(self: Path, *args, **kwargs):
        target = Path(os.path.abspath(self))
        if any(target != r and r in target.parents for r in blocked):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)


def test_wrap_falls_back_to_tmpfs_when_scratch_cannot_be_made(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    fake_mnt = tmp_path / "mnt"
    fake_mnt.mkdir()
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(fake_mnt),))

    # Make all XDG candidate parents unwritable so home scratch creation fails.
    blocked_cache = tmp_path / "blocked-cache"
    blocked_state = tmp_path / "blocked-state"
    blocked_data = tmp_path / "blocked-data"
    for d in (blocked_cache, blocked_state, blocked_data):
        d.mkdir(mode=0o500)
    monkeypatch.setenv("XDG_CACHE_HOME", str(blocked_cache))
    monkeypatch.setenv("XDG_STATE_HOME", str(blocked_state))
    monkeypatch.setenv("XDG_DATA_HOME", str(blocked_data))
    _refuse_mkdir_under(monkeypatch, blocked_cache, blocked_state, blocked_data)

    try:
        with caplog.at_level(logging.WARNING, logger=gamesandbox.__name__):
            scratch = gamesandbox.SandboxScratch.create(
                home=layout["home"],
                prefix=layout["prefix"],
                install_dir=layout["install_dir"],
            )
        assert scratch.home_dir is None
        assert str(fake_mnt.resolve()) not in scratch.mount_dirs
        warnings = [rec.message for rec in caplog.records]
        assert any("home" in msg and "tmpfs" in msg.lower() for msg in warnings)
        assert any(f"/{fake_mnt.name};" in msg and "tmpfs" in msg.lower() for msg in warnings)

        argv, _env = gamesandbox.wrap(
            ["umu-run", "game.exe"],
            layout["env"],
            prefix=layout["prefix"],
            install_dir=layout["install_dir"],
            home=layout["home"],
            scratch_home=scratch.home_dir,
            scratch_mounts=scratch.mount_dirs,
        )
        tmpfs = _tmpfs_targets(_flags(argv))
        assert str(layout["home"].resolve()) in tmpfs
        assert str(fake_mnt.resolve()) in tmpfs
    finally:
        for d in (blocked_cache, blocked_state, blocked_data):
            d.chmod(0o700)


# ---- Home scratch placement & fallback -----------------------------------------------------
def test_home_scratch_checks_st_dev_and_falls_back_to_state_then_data(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    real_stat = Path.stat
    cache_root = paths.cache_dir().parent.resolve()
    state_root = paths.state_dir().parent.resolve()

    def fake_stat(self: Path, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        resolved = Path(os.path.realpath(self))  # not resolve(): it calls stat on 3.12
        if resolved == cache_root or cache_root in resolved.parents:
            return SimpleNamespace(st_dev=st.st_dev + 999, st_mode=st.st_mode)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)
    scratch = gamesandbox.SandboxScratch.create(home=layout["home"], prefix=layout["prefix"])
    try:
        assert scratch.home_dir is not None
        assert paths.state_dir().resolve() in scratch.home_dir.resolve().parents
    finally:
        scratch.cleanup()

    # Now make state_dir also have a different st_dev -> falls back to data_dir.
    def fake_stat_both(self: Path, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        resolved = Path(os.path.realpath(self))  # not resolve(): it calls stat on 3.12
        if (
            resolved == cache_root
            or cache_root in resolved.parents
            or resolved == state_root
            or state_root in resolved.parents
        ):
            return SimpleNamespace(st_dev=st.st_dev + 999, st_mode=st.st_mode)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat_both)
    scratch2 = gamesandbox.SandboxScratch.create(home=layout["home"], prefix=layout["prefix"])
    try:
        assert scratch2.home_dir is not None
        assert paths.data_dir().resolve() in scratch2.home_dir.resolve().parents
    finally:
        scratch2.cleanup()


def test_home_scratch_never_placed_inside_a_bound_folder(layout):
    # Suppose install_dir covers cache_dir: scratch must skip cache_dir and pick state_dir.
    cache_bound = paths.cache_dir()
    cache_bound.mkdir(parents=True, exist_ok=True)
    scratch = gamesandbox.SandboxScratch.create(
        home=layout["home"],
        prefix=layout["prefix"],
        install_dir=cache_bound,
    )
    try:
        assert scratch.home_dir is not None
        assert not gamesandbox._inside(scratch.home_dir.resolve(), cache_bound.resolve())
        assert paths.state_dir().resolve() in scratch.home_dir.resolve().parents
    finally:
        scratch.cleanup()


# ---- Hidden mounts placement (game disk vs home disk, symlink, unwritable, RO, network) ----
def test_hidden_mount_uses_game_disk_when_install_dir_under_mnt_else_home_disk(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    real_mnt = tmp_path / "var-mnt"
    real_mnt.mkdir()
    link_mnt = tmp_path / "mnt"
    link_mnt.symlink_to(real_mnt)
    other_media = tmp_path / "media"
    other_media.mkdir()
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(link_mnt), str(other_media)))

    game_root = real_mnt / "games" / "Nadare" / "ZZZ"
    install_dir = game_root / "install"
    install_dir.mkdir(parents=True)

    scratch = gamesandbox.SandboxScratch.create(
        home=layout["home"],
        prefix=layout["prefix"],
        install_dir=install_dir,
    )
    try:
        mnt_key = str(real_mnt.resolve())
        media_key = str(other_media.resolve())
        assert mnt_key in scratch.mount_dirs
        assert media_key in scratch.mount_dirs

        # /mnt (resolved to var-mnt) uses .nadare-sandbox-scratch next to install_dir.
        mnt_dir = scratch.mount_dirs[mnt_key].resolve()
        expected_base = (game_root / ".nadare-sandbox-scratch").resolve()
        assert expected_base in mnt_dir.parents
        assert not gamesandbox._inside(mnt_dir, install_dir.resolve())
        assert not gamesandbox._inside(mnt_dir, layout["prefix"].resolve())

        # /media has no game under it -> uses home's scratch run dir.
        media_dir = scratch.mount_dirs[media_key].resolve()
        assert scratch.home_dir is not None
        assert scratch.home_dir.parent.resolve() in media_dir.parents
        assert list(other_media.iterdir()) == []
    finally:
        scratch.cleanup()
    # Cleanup removed the disk run dir too.
    assert not mnt_dir.exists()


def test_hidden_mount_uses_prefix_disk_when_no_install_dir_under_mnt(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_mnt = tmp_path / "mnt"
    game_root = fake_mnt / "disk" / "NIKKE"
    prefix = game_root / "prefix"
    prefix.mkdir(parents=True)
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(fake_mnt),))

    scratch = gamesandbox.SandboxScratch.create(
        home=layout["home"],
        prefix=prefix,
        install_dir=None,
    )
    try:
        mnt_dir = scratch.mount_dirs[str(fake_mnt.resolve())].resolve()
        assert (game_root / ".nadare-sandbox-scratch").resolve() in mnt_dir.parents
    finally:
        scratch.cleanup()


def test_unwritable_parent_on_game_disk_falls_back_to_home_disk(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_mnt = tmp_path / "mnt"
    parent = fake_mnt / "disk" / "LockedParent"
    install_dir = parent / "install"
    install_dir.mkdir(parents=True)
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(fake_mnt),))

    parent.chmod(0o500)
    _refuse_mkdir_under(monkeypatch, parent)
    try:
        scratch = gamesandbox.SandboxScratch.create(
            home=layout["home"],
            prefix=layout["prefix"],
            install_dir=install_dir,
        )
        try:
            assert scratch.home_dir is not None
            mnt_dir = scratch.mount_dirs[str(fake_mnt.resolve())].resolve()
            assert scratch.home_dir.parent.resolve() in mnt_dir.parents
            assert not (parent / ".nadare-sandbox-scratch").exists()
        finally:
            scratch.cleanup()
    finally:
        parent.chmod(0o700)


@pytest.mark.parametrize("kind", ["mount-root", "readonly", "network", "inside-prefix"])
def test_never_writes_scratch_to_mount_roots_ro_network_or_inside_prefix(
    layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
):
    fake_mnt = tmp_path / "mnt"
    fake_mnt.mkdir()
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(fake_mnt),))

    prefix = layout["prefix"]
    if kind == "mount-root":
        # install_dir directly inside /mnt -> parent IS /mnt (a hidden mount root).
        install_dir = fake_mnt / "Game"
        install_dir.mkdir()
        forbidden_parent = fake_mnt
    elif kind == "inside-prefix":
        # Prefix directly inside fake_mnt (parent == mount root) and install_dir inside prefix:
        # scratch must never land inside prefix or on the mount root.
        prefix = fake_mnt / "PrefixAtRoot"
        install_dir = prefix / "drive_c" / "Game"
        install_dir.mkdir(parents=True)
        forbidden_parent = install_dir.parent
    else:
        install_dir = fake_mnt / "disk" / "Game" / "install"
        install_dir.mkdir(parents=True)
        forbidden_parent = install_dir.parent

    if kind == "readonly":
        real_statvfs = os.statvfs

        def fake_statvfs(path):
            res = real_statvfs(path)
            if gamesandbox._inside(Path(path).resolve(), fake_mnt.resolve()):
                return SimpleNamespace(f_flag=res.f_flag | os.ST_RDONLY)
            return res

        monkeypatch.setattr(os, "statvfs", fake_statvfs)
    elif kind == "network":
        real_fs_type = fstype.fs_type

        def fake_fs_type(path):
            if gamesandbox._inside(Path(path).resolve(), fake_mnt.resolve()):
                return "nfs4"
            return real_fs_type(path)

        monkeypatch.setattr(fstype, "fs_type", fake_fs_type)

    scratch = gamesandbox.SandboxScratch.create(
        home=layout["home"],
        prefix=prefix,
        install_dir=install_dir,
    )
    try:
        assert scratch.home_dir is not None
        mnt_dir = scratch.mount_dirs[str(fake_mnt.resolve())].resolve()
        assert scratch.home_dir.parent.resolve() in mnt_dir.parents
        assert not (forbidden_parent / ".nadare-sandbox-scratch").exists()
        assert not (fake_mnt / ".nadare-sandbox-scratch").exists()
    finally:
        scratch.cleanup()


# ---- Cleanup (0o000 subdirs & symlinks) and dead-run sweep ---------------------------------
def test_cleanup_removes_000_subdirs_and_never_follows_symlinks_out(layout, tmp_path: Path):
    outside = tmp_path / "outside-precious"
    outside_sub = outside / "keep-locked"
    outside_sub.mkdir(parents=True)
    precious = outside / "secret.txt"
    precious.write_text("do not delete")
    outside_sub.chmod(0o500)

    scratch = gamesandbox.SandboxScratch.create(home=layout["home"], prefix=layout["prefix"])
    assert scratch.home_dir is not None
    run_dir = scratch.home_dir.parent

    # Game creates nested 0o000 dirs with a file inside AND a symlink pointing outside.
    locked = scratch.home_dir / "locked"
    nested = locked / "deep"
    nested.mkdir(parents=True)
    (nested / "data.bin").write_bytes(b"stray")
    (scratch.home_dir / "escape-link").symlink_to(outside, target_is_directory=True)
    (locked / "file-link").symlink_to(precious)
    nested.chmod(0o000)
    locked.chmod(0o000)

    try:
        scratch.cleanup()
        assert not run_dir.exists()
        # Outside target and its permissions are completely untouched.
        assert precious.read_text() == "do not delete"
        assert (outside_sub.stat().st_mode & 0o777) == 0o500
    finally:
        outside_sub.chmod(0o700)
        for d in (locked, nested):
            if d.exists():
                d.chmod(0o700)


def test_sweep_removes_dead_runs_and_keeps_live_locked_run(layout):
    live = gamesandbox.SandboxScratch.create(home=layout["home"], prefix=layout["prefix"])
    assert live.home_dir is not None
    live_run = live.home_dir.parent
    base = live_run.parent

    # Plant a dead run (unlocked .lock + a 0o000 subdir inside).
    dead_run = base / "run-999999-dead00"
    dead_sub = dead_run / "home" / "locked"
    dead_sub.mkdir(parents=True)
    (dead_sub / "x").write_text("leftover")
    (dead_run / ".lock").touch()
    dead_sub.chmod(0o000)

    second = gamesandbox.SandboxScratch.create(home=layout["home"], prefix=layout["prefix"])
    try:
        assert not dead_run.exists()
        assert live_run.is_dir()
        assert second.home_dir is not None and second.home_dir.parent.is_dir()
    finally:
        if dead_sub.exists():
            dead_sub.chmod(0o700)
        second.cleanup()
        live.cleanup()
    assert not live_run.exists()


# ---- SandboxMixin & links=False caller cleanup ---------------------------------------------
class _FakeMixin(SandboxMixin):
    supports_secure_mode = True
    sandbox_default_on = True

    def __init__(self, tmp_path: Path):
        self.ctx = SimpleNamespace(profile={"secure_mode": True}, emit=lambda event: None)
        self._prefix = tmp_path / "prefix"
        self._prefix.mkdir(parents=True, exist_ok=True)
        self._game = tmp_path / "game"
        self._game.mkdir(parents=True, exist_ok=True)

    def _sandbox_prefix(self) -> Path:
        return self._prefix

    def _sandbox_game_dir(self) -> Path | None:
        return self._game

    def _sandbox_check(self, subject: str) -> gamesandbox.Located:
        return gamesandbox.Located(binary="/usr/bin/bwrap")

    def info(self, *args, **kwargs) -> None:
        pass


def test_sandbox_mixin_cleans_scratch_on_wrap_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = _FakeMixin(tmp_path)
    monkeypatch.setattr(
        gamesandbox, "wrap", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError, match="boom"):
        backend._secure_wrap(["wine", "game.exe"], {}, links=False)
    assert backend._sandbox_scratch is None
    scratch_base = paths.cache_dir() / gamesandbox._SCRATCH_FOLDER
    assert not scratch_base.exists() or list(scratch_base.iterdir()) == []


def test_installer_silent_and_window_clean_scratch_after_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(gamesandbox, "DEFAULT_ON", True)
    monkeypatch.setattr(gamesandbox.shutil, "which", lambda name, **_kw: "/usr/bin/bwrap")
    monkeypatch.setattr(gamesandbox, "works", lambda binary=gamesandbox.BINARY: (True, ""))
    installer = write_exe(tmp_path / "downloads" / "nikke-wrapper.exe", "MZ")
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    seen_runs: list[Path] = []

    def fake_stream(argv, env, on_line=None, cancel=None, before_stop=None):
        # Verify scratch exists DURING the run.
        flags = _flags(argv)
        real_home = str(Path.home().resolve())
        home_src = next(src for src, dst in _pairs(flags, "--bind") if dst == real_home)
        assert Path(home_src).is_dir()
        seen_runs.append(Path(home_src).parent)
        write_exe(prefix / "drive_c" / "NIKKE" / "Launcher" / "nikke_launcher.exe", "MZ")
        return 0

    def fake_extract(sevenz, archive, outdir, run=None):
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "nikkeminiloader.exe").write_text("MZ")

    monkeypatch.setattr(ak, "stream", fake_stream)
    patch_everywhere(monkeypatch, wg, "stream", fake_stream)
    monkeypatch.setattr(WineGameBackend, "_ensure_prefix", lambda self: None)
    monkeypatch.setattr(WineGameBackend, "_run_vcredist", lambda self, created=False: None)
    monkeypatch.setattr(WineGameBackend, "_download_installer", lambda self, url: installer)
    monkeypatch.setattr(launcher, "_extract_nsis", fake_extract)
    monkeypatch.delenv("NADARE_NIKKE_SILENT", raising=False)

    # 1. Silent installer path (launcher.py _run_silent_installer, links=False)
    monkeypatch.setattr(sevenzip, "find", lambda **kw: "/usr/bin/7z")
    ctx1 = make_context(
        tmp_path, "launcher-nikke", {"prefix": str(prefix), "wine_binary": "/usr/bin/wine"}
    )
    NikkeBackend(ctx1).install()
    assert len(seen_runs) == 1 and not seen_runs[0].exists()

    # 2. Window installer path (winegame_parts/installer.py _run_installer, links=False)
    monkeypatch.setattr(sevenzip, "find", lambda **kw: None)
    ctx2 = make_context(
        tmp_path, "launcher-nikke", {"prefix": str(prefix), "wine_binary": "/usr/bin/wine"}
    )
    NikkeBackend(ctx2).install()
    assert len(seen_runs) == 2 and not seen_runs[1].exists()


def test_azurpromilia_patcher_cleans_scratch_after_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        gamesandbox, "locate", lambda **_: gamesandbox.Located(binary="/usr/bin/bwrap")
    )
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)
    monkeypatch.setattr(cls, "_wait_for_direct_proton", lambda self, cmd, env: None)

    prefix = tmp_path / "prefix"
    game = tmp_path / "game"
    prefix.mkdir()
    game.mkdir()
    exe = write_exe(tmp_path / "cache" / "AP-English-Patcher.exe", "MZ")
    ctx = make_context(
        tmp_path, azurpromilia.KIND, {"prefix": str(prefix), "install_dir": str(game)}
    )
    backend = cls(ctx)
    monkeypatch.setattr(
        backend,
        "_prefix_command",
        lambda args, extra_env=None, *, sandboxed=False: (["umu-run", *args], {}),
    )
    monkeypatch.setattr(backend, "_runtime_before_sandbox", lambda argv, env: None)

    seen_runs: list[Path] = []

    def fake_stream(cmd, env, on_line=None, cancel=None, cwd=None, **kw):
        flags = _flags(cmd)
        real_home = str(Path.home().resolve())
        home_src = next(src for src, dst in _pairs(flags, "--bind") if dst == real_home)
        assert Path(home_src).is_dir()
        seen_runs.append(Path(home_src).parent)
        return 0

    monkeypatch.setattr(azurpromilia, "stream", fake_stream)
    assert backend.run_in_prefix([str(exe)], game, sandbox=True, read_only=(exe,)) == 0
    assert len(seen_runs) == 1 and not seen_runs[0].exists()
    assert backend._sandbox_scratch is None


def _system_python() -> str:
    """A Python the Sandbox can run: a venv or uv Python under the hidden home cannot (#2045)."""
    for candidate in ("/usr/bin/python3", "/usr/local/bin/python3"):
        if os.access(candidate, os.X_OK):
            return candidate
    return sys.executable


# ---- Real bubblewrap integration test ------------------------------------------------------
def test_real_bwrap_reports_disk_statvfs_writes_to_scratch_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
):
    bwrap = gamesandbox.shutil.which(gamesandbox.BINARY)
    if bwrap is None or not gamesandbox.works(bwrap)[0]:
        pytest.skip("working system bwrap not available here")

    # Prefer a real disk directory (/var/tmp) when /tmp is tmpfs so mountinfo proves non-tmpfs.
    disk_parent = Path("/var/tmp") if Path("/var/tmp").is_dir() else None
    if disk_parent is not None and fstype.fs_type(disk_parent) == "tmpfs":
        disk_parent = None

    with tempfile.TemporaryDirectory(prefix="nadare-2045-", dir=disk_parent) as td:
        root = Path(td).resolve()
        host_fs = fstype.fs_type(root)
        home = root / "home"
        prefix = home / "Games" / "g" / "prefix"
        prefix.mkdir(parents=True)
        (home / "host-secret.txt").write_text("real home file")

        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
        monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local/state"))
        monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))

        scratch = gamesandbox.SandboxScratch.create(home=home, prefix=prefix)
        assert scratch.home_dir is not None
        run_dir = scratch.home_dir.parent
        try:
            env = {
                "HOME": str(home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "XDG_CACHE_HOME": str(home / ".cache"),
                "XDG_DATA_HOME": str(home / ".local/share"),
            }
            probe = (
                "import json, os, pathlib\n"
                "home = os.environ['HOME']\n"
                "sv = os.statvfs(home)\n"
                "pathlib.Path(home, 'stray.txt').write_text('from-sandbox')\n"
                "secret_seen = pathlib.Path(home, 'host-secret.txt').exists()\n"
                "mount_fs = None\n"
                "for line in pathlib.Path('/proc/self/mountinfo').read_text().splitlines():\n"
                "    head, sep, tail = line.partition(' - ')\n"
                "    if not sep:\n"
                "        continue\n"
                "    if head.split()[4] == home:\n"
                "        mount_fs = tail.split()[0]\n"
                "print(json.dumps({\n"
                "    'total': sv.f_blocks * sv.f_frsize,\n"
                "    'bavail': sv.f_bavail * sv.f_frsize,\n"
                "    'mount_fs': mount_fs,\n"
                "    'secret_seen': secret_seen,\n"
                "}))\n"
            )
            argv, wrapped_env = gamesandbox.wrap(
                [_system_python(), "-c", probe],
                env,
                prefix=prefix,
                home=home,
                bwrap=bwrap,
                scratch_home=scratch.home_dir,
                scratch_mounts=scratch.mount_dirs,
            )
            host_sv = os.statvfs(home)
            done = subprocess.run(
                argv,
                env=wrapped_env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert done.returncode == 0, done.stderr
            import json

            info = json.loads(done.stdout.strip())
            assert info["secret_seen"] is False
            assert info["total"] == host_sv.f_blocks * host_sv.f_frsize
            # Free space matches the host disk (within 512 MiB of concurrent host activity).
            assert abs(info["bavail"] - host_sv.f_bavail * host_sv.f_frsize) < 512 * 1024 * 1024
            assert info["mount_fs"] == host_fs
            if host_fs != "tmpfs":
                assert info["mount_fs"] != "tmpfs"

            # Stray write landed in scratch, real home untouched.
            assert (scratch.home_dir / "stray.txt").read_text() == "from-sandbox"
            assert not (home / "stray.txt").exists()
            assert (home / "host-secret.txt").read_text() == "real home file"
        finally:
            scratch.cleanup()

        assert not run_dir.exists()
        assert not (home / "stray.txt").exists()
