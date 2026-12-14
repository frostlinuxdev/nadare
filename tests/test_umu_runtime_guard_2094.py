# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2094: a runtime folder a sandboxed game changed is never run by umu outside the Sandbox.

Inside the Sandbox each umu runtime folder stays writable (pressure-vessel needs ``var`` and
the platform folder), so a game could swap ``<rt>/umu`` (which umu runs instead of
``_v2-entry-point``) or add a newer ``*_platform_*`` folder (umu takes the highest). umu
itself replaces a runtime folder whole on install and update, so a real one holds exactly the
names in its ``mtree.txt.gz`` plus the three umu adds; anything else must be removed before launch.
"""

from __future__ import annotations

import fcntl
import gzip
import os
from pathlib import Path

import pytest

from nadare.core import protoncmd, steamrun, umu, umucheck, uninstall_all
from nadare.core.backends import BackendError

NAMES = (
    "VERSIONS.txt",
    "_v2-entry-point",
    "pressure-vessel",
    "run",
    "steamrt4_platform_4.0.20261110.268882",
    "toolmanifest.vdf",
    "var",
)


def _runtime(root: Path, *, mtree: bool = True, link: bool = True) -> Path:
    rt = root / "steamrt4"
    rt.mkdir(parents=True)
    for name in NAMES:
        if "." in name and not name.startswith("steamrt4_platform"):
            (rt / name).write_text("x")
        elif name == "_v2-entry-point" or name == "run":
            (rt / name).write_text("#!/bin/sh\n")
        else:
            (rt / name).mkdir()
    (rt / ".installed.ok").write_text("ok")
    if mtree:
        lines = ["#mtree", ". type=dir"]
        for name in NAMES:
            lines.append(f"./{name} type=file")
            lines.append(f"./{name}/child type=file")
        lines.append("./.ref type=file")
        (rt / "mtree.txt.gz").write_bytes(gzip.compress("\n".join(lines).encode()))
    if link:
        os.symlink("_v2-entry-point", rt / "umu")
    (root / "umu.lock").write_text("")
    (root / "umu-shim").write_text("#!/bin/sh\n")
    return rt


def test_a_runtime_as_umu_left_it_passes(tmp_path):
    _runtime(tmp_path)
    (tmp_path / ".tmpabc").mkdir()  # umu's own install scratch beside the runtime
    assert umucheck.problems(tmp_path) == []


def test_a_missing_root_or_link_is_not_a_problem(tmp_path):
    assert umucheck.problems(tmp_path / "absent") == []
    _runtime(tmp_path, link=False)
    assert umucheck.problems(tmp_path) == []


def test_umu_replaced_by_a_file_is_refused(tmp_path):
    rt = _runtime(tmp_path)
    (rt / "umu").unlink()
    (rt / "umu").write_text("#!/bin/sh\necho owned\n")
    found = umucheck.problems(tmp_path)
    assert len(found) == 1 and "umu" in found[0] and "steamrt4" in found[0]


@pytest.mark.parametrize("target", ["run", "/bin/sh", "./_v2-entry-point", "var/x"])
def test_umu_pointing_anywhere_else_is_refused(tmp_path, target):
    rt = _runtime(tmp_path)
    (rt / "umu").unlink()
    os.symlink(target, rt / "umu")
    assert umucheck.problems(tmp_path)


def test_umu_replaced_by_a_folder_is_refused(tmp_path):
    rt = _runtime(tmp_path)
    (rt / "umu").unlink()
    (rt / "umu").mkdir()
    assert umucheck.problems(tmp_path)


def test_a_new_platform_folder_is_refused(tmp_path):
    rt = _runtime(tmp_path)
    (rt / "steamrt4_platform_9.9.99999999.1").mkdir()
    found = umucheck.problems(tmp_path)
    assert len(found) == 1 and "steamrt4_platform_9.9.99999999.1" in found[0]


def test_any_new_top_level_name_is_refused(tmp_path):
    rt = _runtime(tmp_path)
    (rt / "payload.sh").write_text("#!/bin/sh\n")
    assert "payload.sh" in umucheck.problems(tmp_path)[0]


def test_without_an_mtree_only_the_link_is_checked(tmp_path):
    rt = _runtime(tmp_path, mtree=False)
    (rt / "extra").mkdir()
    assert umucheck.problems(tmp_path) == []
    (rt / "umu").unlink()
    (rt / "umu").write_text("x")
    assert umucheck.problems(tmp_path)


def test_an_unreadable_mtree_skips_the_name_check(tmp_path):
    rt = _runtime(tmp_path)
    (rt / "mtree.txt.gz").write_bytes(b"not gzip")
    (rt / "extra").mkdir()
    assert umucheck.problems(tmp_path) == []


def test_the_check_uses_the_folder_the_launch_will_use(tmp_path, monkeypatch):
    own = tmp_path / "own"
    shared = tmp_path / "shared"
    _runtime(own / "umu")
    rt = _runtime(shared)
    (rt / "evil").mkdir()
    monkeypatch.setattr(umu, "shared_runtime_roots", lambda: [shared])
    umucheck.refuse_if_changed({"UMU_FOLDERS_PATH": str(own)})  # own copy is clean
    with pytest.raises(BackendError) as err:
        umucheck.refuse_if_changed({})
    text = str(err.value)
    assert "evil" in text and "Disk space" in text


def test_proton_argv_refuses_a_changed_runtime(tmp_path, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    (rt / "umu").unlink()
    (rt / "umu").write_text("x")
    monkeypatch.setattr(protoncmd, "resolve_umu", lambda *a, **k: "/opt/umu-run")

    def owned(executable, env, emit=None):
        env["UMU_FOLDERS_PATH"] = str(tmp_path)
        return True

    monkeypatch.setattr(umu, "prepare_runtime", owned)
    with pytest.raises(BackendError):
        protoncmd.proton_argv(
            ["game.exe"],
            proton=tmp_path / "proton",
            prefix=tmp_path / "pfx",
            env={},
            emit=lambda event: None,
        )


def test_the_steam_installer_path_refuses_a_changed_runtime(tmp_path, monkeypatch):
    rt = _runtime(tmp_path / "umu")
    (rt / "steamrt4_platform_9").mkdir()

    def owned(executable, env, emit=None):
        env["UMU_FOLDERS_PATH"] = str(tmp_path)
        return True

    monkeypatch.setattr(umu, "prepare_runtime", owned)
    with pytest.raises(BackendError):
        steamrun.umu_run_command(
            umu_run="/opt/umu-run",
            proton=tmp_path / "p/proton",
            compat_data=tmp_path / "c",
            client_path=tmp_path / "s",
            args=["x.exe"],
            base_env={},
        )


def test_umus_own_marker_temp_file_is_not_refused(tmp_path):
    """umu writes ``.installed.ok.tmp`` then renames it; a rename that failed leaves it behind."""
    rt = _runtime(tmp_path)
    (rt / ".installed.ok.tmp").write_text("ok")
    assert umucheck.problems(tmp_path) == []


@pytest.mark.parametrize("name", [".installed.ok", ".installed.ok.tmp"])
@pytest.mark.parametrize("kind", ["link", "file-link", "folder"])
def test_umus_marker_names_must_be_plain_files(tmp_path, name, kind):
    """The Sandbox leaves these two writable: a link there would let umu, run outside the
    Sandbox later, write through it to any file (#2142)."""
    rt = _runtime(tmp_path)
    (rt / name).unlink(missing_ok=True)
    if kind == "link":
        (rt / name).symlink_to(tmp_path / "elsewhere")
    elif kind == "file-link":  # a link to a real file is a file to is_file(): still refused
        (tmp_path / "victim").write_text("x")
        (rt / name).symlink_to(tmp_path / "victim")
    else:
        (rt / name).mkdir()
    found = umucheck.problems(tmp_path)
    assert found and name in found[0]


def _changed_runtime(root):
    rt = _runtime(root).rename(root / "steamrt3")
    (rt / "umu-shim").write_text("old")
    return rt


def test_owned_shim_triggers_one_download_even_across_launches(caplog):
    base = umu.runtime_base()
    root = base / "umu"
    rt = _changed_runtime(root)
    other = _runtime(root)
    events = []
    env = {"UMU_FOLDERS_PATH": str(base)}
    umucheck.refuse_if_changed(env, emit=events.append)
    assert not rt.exists()
    assert other.is_dir()
    assert "unexpected umu-shim" in caplog.text
    assert any(e.kind == "step" and "Downloading the Steam Runtime again" in e.message
               for e in events)

    umucheck.refuse_if_changed(env)  # another command before umu has downloaded it
    other.rename(root / "saved")
    _changed_runtime(root)
    with pytest.raises(BackendError, match="umu-shim"):
        umucheck.refuse_if_changed(env)
    assert rt.is_dir()

    (rt / "umu-shim").unlink()
    umucheck.refuse_if_changed(env)  # a clean replacement allows a later, independent repair
    (rt / "umu-shim").touch()
    umucheck.refuse_if_changed(env)
    assert not rt.exists()


@pytest.mark.parametrize("linked", [False, True])
def test_shared_shim_is_refused_and_preserved(linked):
    shared = umu.shared_runtime_roots()[0]
    rt = _changed_runtime(shared)
    env = {}
    if linked:
        base = umu.runtime_base()
        base.mkdir(parents=True)
        (base / "umu").symlink_to(shared)
        env["UMU_FOLDERS_PATH"] = str(base)
    with pytest.raises(BackendError, match="umu-shim") as err:
        umucheck.refuse_if_changed(env)
    assert str(rt if not linked else base / "umu/steamrt3") in str(err.value)
    assert (rt / "umu-shim").read_text() == "old"


def test_repair_refuses_a_running_game_or_locked_update(monkeypatch):
    base = umu.runtime_base()
    rt = _changed_runtime(base / "umu")
    env = {"UMU_FOLDERS_PATH": str(base)}
    with monkeypatch.context() as patch:
        patch.setattr(uninstall_all, "_running_from", lambda root: ["game"])
        with pytest.raises(BackendError):
            umucheck.refuse_if_changed(env)
    with (rt.parent / "umu.lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BackendError):
            umucheck.refuse_if_changed(env)
    assert rt.is_dir()
    umucheck.refuse_if_changed(env)
    assert not rt.exists()


def test_steam_installer_reports_a_runtime_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(umu, "uses_owned_runtime", lambda exe: True)
    rt = _changed_runtime(umu.runtime_base() / "umu")
    events = []
    steamrun.installer_command(
        umu_run=str(umu.managed_path()),
        proton=tmp_path / "proton",
        compat_data=tmp_path,
        client_path=tmp_path,
        args=["installer.exe"],
        base_env={},
        emit=events.append,
    )
    assert not rt.exists()
    assert any("Downloading the Steam Runtime again" in e.message for e in events)
