# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2099: the runtime platform a sandboxed game could change is checked before it runs outside.

The ``*_platform_*`` folder stays writable in the Sandbox (pressure-vessel hard-links its files
into ``var``). Its own file list ``usr-mtree.txt.gz`` sits inside it, but that list's sha256 is
in the runtime's top ``mtree.txt.gz``, which the Sandbox mounts read-only (#2012). A launch in
the Sandbox marks the runtime unchecked; the next launch outside it verifies every file first.
"""

from __future__ import annotations

import gzip
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core import atomicfile, gamesandbox, paths, protoncmd, umu, umucheck, umuplatform
from nadare.core.backends import BackendError
from nadare.core.sandboxed import SandboxMixin

PLAT = "steamrt4_platform_4.0.1"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _runtime(root: Path) -> Path:
    """A runtime folder laid out like steamrt4: content-addressed odd names, links, .ref."""
    rt = root / "steamrt4"
    plat = rt / PLAT
    files = plat / "files"
    (files / "bin").mkdir(parents=True)
    (files / "lib" / "python3").mkdir(parents=True)
    (files / "ab").mkdir()
    sh = b"#!/bin/sh\necho runtime\n"
    odd = b"odd name contents"
    (files / "bin" / "sh").write_bytes(sh)
    os.symlink("sh", files / "bin" / "bash")
    (files / "ab" / "cdef01-1.bin").write_bytes(odd)
    (files / ".ref").write_bytes(b"")
    usr = "\n".join(
        [
            "#mtree",
            ". type=dir",
            "./.ref type=file mode=644 size=0 sha256=" + _sha(b""),
            "./bin type=dir",
            f"./bin/sh type=file mode=755 size={len(sh)} sha256={_sha(sh)}",
            "./bin/bash type=link link=sh",
            "./lib type=dir",
            "./lib/python3 type=dir",
            f"./share/odd\\040name type=file size={len(odd)} sha256={_sha(odd)} "
            "contents=./ab/cdef01-1.bin",
        ]
    ).encode()
    usr_gz = gzip.compress(usr)
    (plat / "usr-mtree.txt.gz").write_bytes(usr_gz)
    meta = b"[Runtime]\nname=test\n"
    (plat / "metadata").write_bytes(meta)
    top = "\n".join(
        [
            "#mtree",
            ". type=dir",
            "./_v2-entry-point type=file size=1 sha256=00",
            f"./{PLAT} type=dir",
            f"./{PLAT}/files type=dir ignore",
            f"./{PLAT}/metadata type=file size={len(meta)} sha256={_sha(meta)}",
            f"./{PLAT}/usr-mtree.txt.gz type=file size={len(usr_gz)} sha256={_sha(usr_gz)}",
        ]
    )
    (rt / "mtree.txt.gz").write_bytes(gzip.compress(top.encode()))
    (rt / "_v2-entry-point").write_text("x")
    os.symlink("_v2-entry-point", rt / "umu")
    return rt


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "state_dir", lambda: tmp_path / "state")
    return tmp_path / "state"


def _platform(rt: Path) -> Path:
    return rt / PLAT


def test_a_clean_platform_verifies(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    assert umuplatform.verify(_platform(rt), rt) == []


def test_ref_is_a_lock_and_may_change(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    (_platform(rt) / "files" / ".ref").write_bytes(b"locked by pressure-vessel")
    assert umuplatform.verify(_platform(rt), rt) == []


def test_a_changed_file_is_found_even_with_its_old_mtime(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    target = _platform(rt) / "files" / "bin" / "sh"
    before = target.stat()
    target.write_bytes(b"#!/bin/sh\necho pwned\n")  # same length, contents differ
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    found = umuplatform.verify(_platform(rt), rt)
    assert found and "bin/sh" in found[0]


def test_a_changed_blob_is_found(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    (_platform(rt) / "files" / "ab" / "cdef01-1.bin").write_bytes(b"other name contents")
    assert umuplatform.verify(_platform(rt), rt)


def test_a_planted_file_is_found(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    (_platform(rt) / "files" / "lib" / "python3" / "evil.pth").write_text("import os\n")
    found = umuplatform.verify(_platform(rt), rt)
    assert found and "evil.pth" in found[0]


def test_a_retargeted_link_is_found(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    link = _platform(rt) / "files" / "bin" / "bash"
    link.unlink()
    os.symlink("/tmp/x", link)
    assert umuplatform.verify(_platform(rt), rt)


def test_a_link_where_a_file_was_is_found(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    target = _platform(rt) / "files" / "bin" / "sh"
    target.unlink()
    os.symlink("/bin/true", target)
    assert umuplatform.verify(_platform(rt), rt)


def test_a_rewritten_file_list_is_found(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    plat = _platform(rt)
    (plat / "files" / "evil").write_text("x")
    usr = gzip.decompress((plat / "usr-mtree.txt.gz").read_bytes()) + b"\n./evil type=file\n"
    (plat / "usr-mtree.txt.gz").write_bytes(gzip.compress(usr))
    found = umuplatform.verify(plat, rt)
    assert found and "usr-mtree.txt.gz" in found[0]


def test_changed_metadata_is_found(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    (_platform(rt) / "metadata").write_bytes(b"[Runtime]\nname=tEst\n")
    assert umuplatform.verify(_platform(rt), rt)


def test_a_new_name_beside_files_is_found(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    (_platform(rt) / "extra").write_text("x")
    assert umuplatform.verify(_platform(rt), rt)


def test_without_a_platform_line_in_the_top_list_nothing_is_checked(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    (rt / "mtree.txt.gz").write_bytes(gzip.compress(b"#mtree\n. type=dir\n"))
    (_platform(rt) / "files" / "evil").write_text("x")
    assert umuplatform.problems(rt, sandboxed=False) == []


def test_a_top_list_without_the_platform_list_hash_checks_nothing(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    lines = gzip.decompress((rt / "mtree.txt.gz").read_bytes()).decode().splitlines()
    kept = "\n".join(line for line in lines if "usr-mtree" not in line)
    (rt / "mtree.txt.gz").write_bytes(gzip.compress(kept.encode()))
    (_platform(rt) / "files" / "evil").write_text("x")
    assert umuplatform.problems(rt, sandboxed=False) == []


def test_verify_runs_once_then_only_after_a_sandboxed_launch(tmp_path, state, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    calls = []
    real = umuplatform.verify
    monkeypatch.setattr(umuplatform, "verify", lambda p, r: calls.append(p) or real(p, r))
    assert umuplatform.problems(rt, sandboxed=False) == []
    assert umuplatform.problems(rt, sandboxed=False) == []
    assert len(calls) == 1  # first launch only
    assert umuplatform.problems(rt, sandboxed=True) == []  # in the Sandbox: mark, no check
    assert len(calls) == 1
    assert umuplatform.problems(rt, sandboxed=False) == []
    assert len(calls) == 2  # the next launch outside checks again


def test_a_stat_change_without_a_sandboxed_launch_checks_again(tmp_path, state, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    assert umuplatform.problems(rt, sandboxed=False) == []
    (_platform(rt) / "files" / "lib" / "python3" / "evil.pth").write_text("x")
    assert umuplatform.problems(rt, sandboxed=False)


def test_a_failed_check_keeps_failing(tmp_path, state):
    rt = _runtime(tmp_path / "umu")
    umuplatform.problems(rt, sandboxed=False)
    umuplatform.problems(rt, sandboxed=True)
    target = _platform(rt) / "files" / "bin" / "sh"
    st = target.stat()
    target.write_bytes(b"#!/bin/sh\necho pwned\n")
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert umuplatform.problems(rt, sandboxed=False)
    assert umuplatform.problems(rt, sandboxed=False)


def test_refuse_if_changed_reports_platform_problems(tmp_path, state, monkeypatch):
    rt = _runtime(tmp_path / "own" / "umu")
    (_platform(rt) / "files" / "evil").write_text("x")
    steps = []
    with pytest.raises(BackendError) as err:
        umucheck.refuse_if_changed({"UMU_FOLDERS_PATH": str(tmp_path / "own")}, emit=steps.append)
    assert "evil" in str(err.value)
    assert steps  # the slow check says what it is doing


def test_a_sandboxed_proton_launch_marks_instead_of_checking(tmp_path, state, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    (_platform(rt) / "files" / "evil").write_text("x")
    monkeypatch.setattr(protoncmd, "resolve_umu", lambda *a, **k: "/opt/umu-run")

    def owned(executable, env, emit=None):
        env["UMU_FOLDERS_PATH"] = str(tmp_path)
        return True

    monkeypatch.setattr(umu, "prepare_runtime", owned)
    monkeypatch.setattr(protoncmd.pvlocales, "prepare", lambda env, cache: {})
    kwargs = dict(proton=tmp_path / "proton", prefix=tmp_path / "pfx", emit=lambda e: None)
    protoncmd.proton_argv(["game.exe"], env={}, sandboxed=True, **kwargs)
    with pytest.raises(BackendError):
        protoncmd.proton_argv(["game.exe"], env={}, sandboxed=False, **kwargs)


def test_one_runtime_check_per_play_with_three_installed_runtimes(tmp_path, state, monkeypatch):
    root = tmp_path / "umu"
    runtimes = [_runtime(root).rename(root / name) for name in ("a", "b", "c")]
    snapshots = []
    snapshot = umuplatform._snapshot

    def count(platform):
        snapshots.append(platform)
        return snapshot(platform)

    monkeypatch.setattr(umuplatform, "_snapshot", count)

    def play(*, sandboxed=False):
        steps = []
        umucheck.refuse_if_changed(
            {"UMU_FOLDERS_PATH": str(tmp_path)}, sandboxed=sandboxed, emit=steps.append
        )
        return sum(
            e.kind == "step" and e.message.startswith("Checking the Steam Runtime files")
            for e in steps
        )

    assert play() == 1
    assert snapshots == [_platform(rt) for rt in runtimes]
    snapshots.clear()
    assert play() == 0
    assert snapshots == [_platform(rt) for rt in runtimes]
    assert play(sandboxed=True) == 0
    assert play() == 1
    (_platform(runtimes[-1]) / "files" / "unexpected").write_text("x")
    with pytest.raises(BackendError, match="unexpected"):
        play()


def test_owned_platform_damage_triggers_one_download(state):
    base = umu.runtime_base()
    env = {"UMU_FOLDERS_PATH": str(base)}
    rt = _runtime(base / "umu")
    (_platform(rt) / "files" / "extra").touch()
    steps = []
    umucheck.refuse_if_changed(env, emit=steps.append)
    assert not rt.exists()
    assert "Downloading the Steam Runtime again" in steps[-1].message
    rt = _runtime(base / "umu")
    (_platform(rt) / "files" / "extra").touch()
    with pytest.raises(BackendError, match="extra"):
        umucheck.refuse_if_changed(env)
    assert rt.is_dir()


def _change_unseen(rt: Path) -> None:
    """Change a library the way a game can: same length, old time."""
    target = _platform(rt) / "files" / "bin" / "sh"
    st = target.stat()
    target.write_bytes(b"#!/bin/sh\necho pwned!!\n"[: st.st_size].ljust(st.st_size, b"#"))
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))


def test_a_sandboxed_launch_during_a_check_is_not_forgotten(tmp_path, state, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    real = umuplatform.verify

    def slow(platform, runtime):
        found = real(platform, runtime)
        umuplatform.problems(rt, sandboxed=True)  # another Nadare starts a sandboxed game
        return found

    monkeypatch.setattr(umuplatform, "verify", slow)
    assert umuplatform.problems(rt, sandboxed=False) == []
    monkeypatch.setattr(umuplatform, "verify", real)
    _change_unseen(rt)
    assert umuplatform.problems(rt, sandboxed=False)


def test_a_mark_that_cannot_be_saved_drops_the_old_clean_record(tmp_path, state, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    assert umuplatform.problems(rt, sandboxed=False) == []

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(atomicfile, "write", full)
        umuplatform.problems(rt, sandboxed=True)
    _change_unseen(rt)
    assert umuplatform.problems(rt, sandboxed=False)


class _Backend(SandboxMixin):
    supports_secure_mode = True
    sandbox_default_on = True

    def __init__(self, base: Path):
        self.ctx = SimpleNamespace(profile={"secure_mode": True}, emit=lambda event: None)
        self.base = base
        (base / "prefix").mkdir(parents=True)
        (base / "game").mkdir()

    def _sandbox_prefix(self) -> Path:
        return self.base / "prefix"

    def _sandbox_game_dir(self) -> Path:
        return self.base / "game"

    def _sandbox_check(self, subject):
        return gamesandbox.Located(binary="/usr/bin/bwrap")

    def info(self, *_args, **_kwargs) -> None:
        pass


def test_a_check_while_a_sandboxed_game_runs_does_not_count_for_the_next_launch(
    tmp_path, state, monkeypatch
):
    rt = _runtime(tmp_path / "own" / "umu")
    env = {"UMU_FOLDERS_PATH": str(tmp_path / "own")}
    monkeypatch.setattr(gamesandbox, "wrap", lambda argv, env, **_k: (argv, env))
    game = _Backend(tmp_path / "one")
    umucheck.refuse_if_changed(env, sandboxed=True)
    game._secure_wrap(["wine", "game.exe"], dict(env), links=False)
    umucheck.refuse_if_changed(env)  # clean now, but the game still runs
    _change_unseen(rt)
    game._cleanup_sandbox()
    with pytest.raises(BackendError):
        umucheck.refuse_if_changed(env)


def test_a_check_between_the_mark_and_the_start_of_the_game_does_not_count(
    tmp_path, state, monkeypatch
):
    rt = _runtime(tmp_path / "own" / "umu")
    env = {"UMU_FOLDERS_PATH": str(tmp_path / "own")}
    monkeypatch.setattr(gamesandbox, "wrap", lambda argv, env, **_k: (argv, env))
    game = _Backend(tmp_path / "one")
    umucheck.refuse_if_changed(env, sandboxed=True)
    umucheck.refuse_if_changed(env)
    game._secure_wrap(["wine", "game.exe"], dict(env), links=False)
    _change_unseen(rt)
    game._cleanup_sandbox()
    with pytest.raises(BackendError):
        umucheck.refuse_if_changed(env)


def test_after_the_sandboxed_game_ends_one_check_is_enough(tmp_path, state, monkeypatch):
    _runtime(tmp_path / "own" / "umu")
    env = {"UMU_FOLDERS_PATH": str(tmp_path / "own")}
    monkeypatch.setattr(gamesandbox, "wrap", lambda argv, env, **_k: (argv, env))
    game = _Backend(tmp_path / "one")
    game._secure_wrap(["wine", "game.exe"], dict(env), links=False)
    game._cleanup_sandbox()
    calls = []
    real = umuplatform.verify
    monkeypatch.setattr(umuplatform, "verify", lambda p, r: calls.append(p) or real(p, r))
    umucheck.refuse_if_changed(env)
    umucheck.refuse_if_changed(env)
    assert len(calls) == 1


def test_a_sandboxed_game_also_marks_umus_default_runtime(tmp_path, state, monkeypatch):
    """The Sandbox binds umu's default folder writable too, whatever runtime the game uses."""
    shared = tmp_path / "share" / "umu"
    monkeypatch.setattr(umu, "shared_runtime_roots", lambda: [shared])
    rt = _runtime(shared)
    umucheck.refuse_if_changed({})
    monkeypatch.setattr(gamesandbox, "wrap", lambda argv, env, **_k: (argv, env))
    game = _Backend(tmp_path / "one")
    env = {"UMU_FOLDERS_PATH": str(tmp_path / "own")}
    umucheck.refuse_if_changed(env, sandboxed=True)
    game._secure_wrap(["wine", "game.exe"], env, links=False)
    _change_unseen(rt)
    game._cleanup_sandbox()
    with pytest.raises(BackendError):
        umucheck.refuse_if_changed({})


def test_a_run_dropped_without_its_cleanup_frees_the_check(tmp_path, state, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    run = umuplatform.SandboxedRun([rt])
    assert umuplatform._sandboxed_run_live()
    del run
    assert not umuplatform._sandboxed_run_live()
