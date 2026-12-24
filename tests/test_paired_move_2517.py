# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2517 step 4: journaled paired Move across 1-2 devices, recovery, and rollback."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from nadare.core import (
    pairedstorage,
    prefixguard,
    relink,
    relocate,
    storage,
)
from nadare.core.config import Config


def _make_existing_game(
    tmp_path: Path, monkeypatch, *, owned_install: bool = True, owned_prefix: bool = True
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    old_home = tmp_path / "ntfs" / "Nadare" / "Silver Palace"
    install_dir = old_home / "install"
    prefix_dir = old_home / "prefix"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"game-binary-bytes")
    (prefix_dir / "drive_c" / "users").mkdir(parents=True)
    (prefix_dir / "system.reg").write_text("WINE REGISTRY\n", encoding="utf-8")

    cfg = Config.load(tmp_path / "config.json")
    owned_trees: list[str] = []
    owned_paths: dict[str, str] = {}
    if owned_install:
        owned_trees.append("install_dir")
        owned_paths["install_dir"] = str(install_dir.resolve())
    if owned_prefix:
        owned_trees.append("prefix")
        owned_paths["prefix"] = str(prefix_dir.resolve())
    values = {
        "backend": "direct-silverpalace",
        "title": "Silver Palace",
        "install_dir": str(install_dir),
        "prefix": str(prefix_dir),
        storage.INSTALLED_PATHS_KEY: {
            "install_dir": str(install_dir),
            "prefix": str(prefix_dir),
        },
    }
    if owned_trees:
        values["owned_trees"] = owned_trees
        values["owned_paths"] = owned_paths
    if owned_install and owned_prefix:
        values["owned_dirs"] = [str(old_home)]
    cfg.add_profile("silverpalace", **values)
    cfg.save()
    return cfg, old_home, install_dir, prefix_dir


@pytest.mark.parametrize("same_device", [True, False])
def test_split_move_keeps_game_files_untouched_and_moves_prefix_to_linux(
    tmp_path, monkeypatch, same_device
):
    from nadare.core import pairedmove

    cfg, old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: same_device)

    move = pairedmove.plan(
        cfg,
        "silverpalace",
        prefix_library=linux_lib,
        keep_install_in_place=True,
    )
    assert [step.role for step in move.steps] == ["prefix"]
    assert move.unchanged_role == "install"
    assert move.install_path == install_dir.resolve()

    install_before = (install_dir / "SilverPalaceClient.exe").read_bytes()
    result = pairedmove.execute(cfg, move)
    assert result.committed is True

    # Game files stayed untouched at the exact same location.
    assert install_dir.is_dir()
    assert (install_dir / "SilverPalaceClient.exe").read_bytes() == install_before

    # Prefix moved to Linux library, original prefix cleaned up only after durable config save.
    new_prefix = Path(cfg.profiles["silverpalace"]["prefix"])
    assert new_prefix.is_relative_to(linux_lib.resolve())
    assert (new_prefix / "drive_c").is_dir()
    assert (new_prefix / "system.reg").read_text(encoding="utf-8") == "WINE REGISTRY\n"
    assert not prefix_dir.exists()

    # Saved config on disk has schema-2 paired layout and no active journal.
    reloaded = Config.load(cfg.path)
    profile = reloaded.profiles["silverpalace"]
    assert pairedmove.JOURNAL_KEY not in profile
    layout = pairedstorage.active_layout(profile)
    assert layout is not None
    assert layout.install.path == install_dir.resolve()
    assert layout.prefix.path == new_prefix.resolve()
    assert layout.install.owned is True
    assert layout.prefix.owned is True
    assert pairedstorage.verify_half_proof(layout.install) is True
    assert pairedstorage.verify_half_proof(layout.prefix) is True


def test_split_move_keeps_unowned_original_prefix_on_cross_device_copy(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _old_home, _install_dir, prefix_dir = _make_existing_game(
        tmp_path, monkeypatch, owned_install=False, owned_prefix=False
    )
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: False)

    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux_lib, keep_install_in_place=True
    )
    result = pairedmove.execute(cfg, move)
    assert result.committed is True
    # Nadare did not own the original prefix, so the original is kept on cross-device copy!
    assert prefix_dir.is_dir()
    assert prefix_dir in result.kept_originals
    layout = pairedstorage.active_layout(cfg.profiles["silverpalace"])
    assert layout is not None
    assert layout.install.owned is False
    assert layout.prefix.owned is True


def test_move_both_halves_across_two_devices_verifies_config_before_cleanup(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    ntfs2 = tmp_path / "ntfs2"
    linux2 = tmp_path / "linux2"
    ntfs2.mkdir()
    linux2.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: False)

    # Track ordering: config.save MUST write new paths before remove_original runs.
    events: list[str] = []
    real_save = cfg.save
    real_remove = relocate.remove_original

    def tracked_save():
        real_save()
        saved = json.loads(cfg.path.read_text(encoding="utf-8"))["profiles"]["silverpalace"]
        if str(ntfs2) in saved.get("install_dir", "") and str(linux2) in saved.get("prefix", ""):
            events.append("saved_new_config")

    def tracked_remove(old, new, **kwargs):
        events.append(f"remove_original:{old.name}")
        return real_remove(old, new, **kwargs)

    monkeypatch.setattr(cfg, "save", tracked_save)
    monkeypatch.setattr(relocate, "remove_original", tracked_remove)

    move = pairedmove.plan(
        cfg,
        "silverpalace",
        install_library=ntfs2,
        prefix_library=linux2,
    )
    assert [step.role for step in move.steps] == ["install", "prefix"]
    result = pairedmove.execute(cfg, move)
    assert result.committed is True
    assert "saved_new_config" in events
    save_idx = events.index("saved_new_config")
    remove_indices = [i for i, e in enumerate(events) if e.startswith("remove_original:")]
    assert len(remove_indices) == 2
    assert all(i > save_idx for i in remove_indices)
    assert not install_dir.exists()
    assert not prefix_dir.exists()


def test_plan_refuses_unsuitable_prefix_drive_and_missing_source(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    bad_drive = tmp_path / "bad_ntfs"
    bad_drive.mkdir()
    monkeypatch.setattr(
        prefixguard,
        "destination_problem",
        lambda p, **kw: "cannot create c:" if Path(p).is_relative_to(bad_drive) else None,
    )
    with pytest.raises(relink.RelinkError, match="c:"):
        pairedmove.plan(cfg, "silverpalace", prefix_library=bad_drive, keep_install_in_place=True)

    # Missing install_dir blocks planning before touching anything.
    (install_dir / "SilverPalaceClient.exe").unlink()
    install_dir.rmdir()
    good_linux = tmp_path / "good_linux"
    good_linux.mkdir()
    with pytest.raises(relink.RelinkError, match="Folder missing"):
        pairedmove.plan(cfg, "silverpalace", prefix_library=good_linux, keep_install_in_place=True)
    assert prefix_dir.is_dir()


def test_rollback_when_second_step_fails_mid_move(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    ntfs2 = tmp_path / "ntfs2"
    linux2 = tmp_path / "linux2"
    ntfs2.mkdir()
    linux2.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)

    calls = 0
    real_move_tree = relocate.move_tree

    def fail_second(src, dst, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise relocate.RelocateError("simulated disk full on second step")
        return real_move_tree(src, dst, **kwargs)

    monkeypatch.setattr(relocate, "move_tree", fail_second)
    move = pairedmove.plan(cfg, "silverpalace", install_library=ntfs2, prefix_library=linux2)
    with pytest.raises(relocate.RelocateError, match="simulated disk full"):
        pairedmove.execute(cfg, move)

    # Step 1 (install) was renamed back to its original location; both originals intact!
    assert (install_dir / "SilverPalaceClient.exe").read_bytes() == b"game-binary-bytes"
    assert (prefix_dir / "drive_c").is_dir()
    assert not (ntfs2 / "Nadare" / "Silver Palace" / "install").exists()
    assert pairedmove.JOURNAL_KEY not in cfg.profiles["silverpalace"]


def test_interruption_at_every_phase_and_retry_after_drive_disappears(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    # Case A: Interrupted in "prepared" (before anything moved).
    cfg_a, _oh, inst_a, pref_a = _make_existing_game(tmp_path / "case_a", monkeypatch)
    linux_a = tmp_path / "case_a" / "linux"
    linux_a.mkdir()
    move_a = pairedmove.plan(
        cfg_a, "silverpalace", prefix_library=linux_a, keep_install_in_place=True
    )
    pairedmove.begin_journal(cfg_a, move_a)
    notes_a = pairedmove.finish_interrupted(cfg_a)
    assert notes_a
    assert pairedmove.JOURNAL_KEY not in cfg_a.profiles["silverpalace"]
    assert inst_a.is_dir() and pref_a.is_dir()

    # Case B: Interrupted in "moving" (step 1 done via rename, process crashed before step 2).
    cfg_b, _oh, inst_b, pref_b = _make_existing_game(tmp_path / "case_b", monkeypatch)
    ntfs_b = tmp_path / "case_b" / "ntfs2"
    linux_b = tmp_path / "case_b" / "linux2"
    ntfs_b.mkdir()
    linux_b.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)
    move_b = pairedmove.plan(cfg_b, "silverpalace", install_library=ntfs_b, prefix_library=linux_b)
    journal_b = pairedmove.begin_journal(cfg_b, move_b)
    step0 = move_b.steps[0]
    step0.destination.parent.mkdir(parents=True, exist_ok=True)
    os.rename(step0.source, step0.destination)
    journal_b["phase"] = "moving"
    journal_b["steps"][0]["done"] = True
    journal_b["steps"][0]["method"] = "rename"
    cfg_b.save()

    # Recovery rolls step 1 back cleanly!
    notes_b = pairedmove.finish_interrupted(cfg_b)
    assert any("put back" in n.lower() or "rolled back" in n.lower() for n in notes_b)
    assert (inst_b / "SilverPalaceClient.exe").is_file()
    assert (pref_b / "drive_c").is_dir()
    assert not step0.destination.exists()
    assert pairedmove.JOURNAL_KEY not in cfg_b.profiles["silverpalace"]

    # Case C: Interrupted in "staged" (all steps done, crash before commit), THEN unchanged drive
    # disappears, THEN drive returns and recovery finishes + cleans up cleanly!
    cfg_c, _oh, inst_c, pref_c = _make_existing_game(tmp_path / "case_c", monkeypatch)
    linux_c = tmp_path / "case_c" / "linux"
    linux_c.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)
    move_c = pairedmove.plan(
        cfg_c, "silverpalace", prefix_library=linux_c, keep_install_in_place=True
    )
    journal_c = pairedmove.begin_journal(cfg_c, move_c)
    pstep = move_c.steps[0]
    pstep.destination.parent.mkdir(parents=True, exist_ok=True)
    os.rename(pstep.source, pstep.destination)
    journal_c["phase"] = "staged"
    journal_c["steps"][0]["done"] = True
    journal_c["steps"][0]["method"] = "rename"
    cfg_c.save()

    # Drive holding unchanged install disappears before recovery!
    hidden = tmp_path / "case_c" / "unplugged_ntfs"
    inst_c.rename(hidden)
    notes_missing = pairedmove.finish_interrupted(cfg_c)
    assert notes_missing
    assert pairedmove.JOURNAL_KEY in cfg_c.profiles["silverpalace"]  # journal KEPT!
    assert pstep.destination.is_dir()  # moved prefix untouched!

    # Drive returns! Now recovery finishes and commits cleanly.
    hidden.rename(inst_c)
    notes_done = pairedmove.finish_interrupted(cfg_c)
    assert any("finished" in n.lower() for n in notes_done)
    cfg_c.save()
    assert pairedmove.JOURNAL_KEY not in cfg_c.profiles["silverpalace"]
    layout_c = pairedstorage.active_layout(cfg_c.profiles["silverpalace"])
    assert layout_c is not None
    assert layout_c.prefix.path == pstep.destination.resolve()
    assert layout_c.install.path == inst_c.resolve()


def test_commit_save_failure_never_deletes_originals(tmp_path, monkeypatch):
    from nadare.core import folderproof, pairedmove

    # Start from an ALREADY-PAIRED stamped game so we prove unchanged markers are byte-identical!
    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path / "base", monkeypatch)
    linux1 = tmp_path / "base" / "linux1"
    linux2 = tmp_path / "base" / "linux2"
    linux1.mkdir()
    linux2.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: False)
    first_move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux1, keep_install_in_place=True
    )
    pairedmove.execute(cfg, first_move)
    paired_prefix = Path(cfg.profiles["silverpalace"]["prefix"])
    marker_path = install_dir / folderproof.marker_name("pair")
    marker_before = marker_path.read_bytes()

    # Now attempt a second cross-device prefix-only move whose commit config.save() fails!
    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux2, keep_install_in_place=True
    )
    real_save = cfg.save

    def fail_commit_save():
        if str(linux2) in str(cfg.profiles["silverpalace"].get("prefix", "")):
            raise OSError("disk full saving config")
        real_save()

    monkeypatch.setattr(cfg, "save", fail_commit_save)
    with pytest.raises(OSError, match="disk full saving config"):
        pairedmove.execute(cfg, move)

    # 1. Unchanged install half's pair marker on disk MUST be byte-identical (#2517 B-2)!
    assert marker_path.read_bytes() == marker_before
    # 2. Original prefix MUST still be intact and staged copy rolled back (#2517 A-4)!
    assert (paired_prefix / "drive_c").is_dir()
    assert (install_dir / "SilverPalaceClient.exe").is_file()
    assert not move.prefix_path.exists()
    # 3. Reloading config from disk and running finish_interrupted leaves storage healthy!
    reloaded = Config.load(cfg.path)
    pairedmove.finish_interrupted(reloaded)
    reloaded2 = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY not in reloaded2.profiles["silverpalace"]
    assert (
        storage.check_profile_storage(
            reloaded2.profiles["silverpalace"],
            install_dir=install_dir,
            prefix=Path(reloaded2.profiles["silverpalace"]["prefix"]),
        )
        is None
    )


@pytest.mark.parametrize("same_device", [True, False])
def test_crash_after_move_tree_before_done_save_rename_and_copy(
    tmp_path, monkeypatch, same_device
):
    """Real fault injection: crash immediately after move_tree returns, before done=True saves."""
    from nadare.core import pairedmove

    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: same_device)
    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux_lib, keep_install_in_place=True
    )

    real_move_tree = relocate.move_tree
    moved_once = False

    def spy_move_tree(*args, **kwargs):
        nonlocal moved_once
        res = real_move_tree(*args, **kwargs)
        moved_once = True
        return res

    real_save = cfg.save

    class _SimulatedCrash(BaseException):
        pass

    def crash_on_done_save():
        if moved_once:
            # Simulate SIGKILL: abort WITHOUT running execute()'s rollback handler.
            raise _SimulatedCrash("power cut before done save")
        real_save()

    monkeypatch.setattr(relocate, "move_tree", spy_move_tree)
    monkeypatch.setattr(cfg, "save", crash_on_done_save)
    # Also bypass execute()'s except rollback so disk state truly reflects a hard process kill!
    monkeypatch.setattr(pairedmove, "_rollback_step", lambda _entry: False)
    with pytest.raises(_SimulatedCrash):
        pairedmove.execute(cfg, move)
    monkeypatch.undo()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))

    # Reload from disk: journal still has phase="moving", done=False, method=None!
    reloaded = Config.load(cfg.path)
    j = reloaded.profiles["silverpalace"][pairedmove.JOURNAL_KEY]
    assert j["phase"] == "moving"
    assert j["steps"][0]["done"] is False
    if same_device:
        assert not prefix_dir.exists()
        assert move.prefix_path.is_dir()
    else:
        assert prefix_dir.is_dir()
        assert move.prefix_path.is_dir()

    notes = pairedmove.finish_interrupted(reloaded)
    assert notes
    # Recovery MUST save config to disk itself, restore/clean cleanly, and never strand files!
    after = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY not in after.profiles["silverpalace"]
    assert (prefix_dir / "drive_c").is_dir()
    assert not move.prefix_path.exists()
    assert (install_dir / "SilverPalaceClient.exe").is_file()
    assert (
        storage.check_profile_storage(
            after.profiles["silverpalace"],
            install_dir=install_dir,
            prefix=prefix_dir,
        )
        is None
    )


def test_crash_mid_copy_cleans_verified_partial_and_keeps_unverified_partial(tmp_path, monkeypatch):
    """Real fault injection: crash mid-copy leaving .nadare-partial on disk (#2517 A-1)."""
    from nadare.core import pairedmove

    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: False)
    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux_lib, keep_install_in_place=True
    )

    class _MidCopyKill(BaseException):
        pass

    partial_path = move.prefix_path.with_name(move.prefix_path.name + relocate.PARTIAL_SUFFIX)

    # Simulate SIGKILL during _copy: leave partial on disk without move_tree cleaning it up.
    def kill_during_copy(src, dst, *_a, **_k):
        (dst / "partial_file.bin").write_bytes(b"half")
        raise _MidCopyKill("SIGKILL mid-copy")

    monkeypatch.setattr(relocate, "_copy", kill_during_copy)
    monkeypatch.setattr(pairedmove, "_rollback_step", lambda _: False)
    with pytest.raises(_MidCopyKill):
        pairedmove.execute(cfg, move)
    monkeypatch.undo()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))

    assert partial_path.is_dir()
    reloaded = Config.load(cfg.path)
    step0 = reloaded.profiles["silverpalace"][pairedmove.JOURNAL_KEY]["steps"][0]
    assert step0.get("partial_proof")
    notes = pairedmove.finish_interrupted(reloaded)
    assert notes
    assert not partial_path.exists()
    after = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY not in after.profiles["silverpalace"]
    assert (prefix_dir / "drive_c").is_dir()

    # Negative check: an unverified .nadare-partial (no matching partial_proof) is NEVER deleted.
    cfg2, _oh2, _inst2, _pref2 = _make_existing_game(tmp_path / "unverified", monkeypatch)
    linux2 = tmp_path / "unverified" / "linux"
    linux2.mkdir()
    move2 = pairedmove.plan(
        cfg2, "silverpalace", prefix_library=linux2, keep_install_in_place=True
    )
    pairedmove.begin_journal(cfg2, move2)
    stranger_partial = move2.prefix_path.with_name(move2.prefix_path.name + relocate.PARTIAL_SUFFIX)
    stranger_partial.mkdir(parents=True)
    (stranger_partial / "user_data.txt").write_text("keep me", encoding="utf-8")
    pairedmove.finish_interrupted(cfg2)
    assert (stranger_partial / "user_data.txt").is_file()
    assert pairedmove.JOURNAL_KEY in cfg2.profiles["silverpalace"]


def test_recovery_survives_st_dev_change_on_remount(tmp_path, monkeypatch):
    """Unchanged NTFS half returning with a new st_dev still verifies in finish_interrupted."""
    from nadare.core import folderproof, pairedmove

    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)
    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux_lib, keep_install_in_place=True
    )
    journal = pairedmove.begin_journal(cfg, move)
    step = move.steps[0]
    step.destination.parent.mkdir(parents=True, exist_ok=True)
    os.rename(step.source, step.destination)
    journal["phase"] = "staged"
    journal["steps"][0]["done"] = True
    journal["steps"][0]["method"] = "rename"
    cfg.save()

    real_fstat = os.fstat
    install_ino = os.stat(install_dir).st_ino

    def shifted_ntfs_dev(fd: int):
        st = real_fstat(fd)
        if st.st_ino == install_ino:
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev + 7777,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )
        return st

    monkeypatch.setattr(folderproof.os, "fstat", shifted_ntfs_dev)
    reloaded = Config.load(cfg.path)
    notes = pairedmove.finish_interrupted(reloaded)
    assert any("finished" in n.lower() for n in notes)
    after = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY not in after.profiles["silverpalace"]
    assert (
        storage.check_profile_storage(
            after.profiles["silverpalace"],
            install_dir=install_dir,
            prefix=step.destination,
        )
        is None
    )


def test_execute_and_recovery_acquire_operation_lock_and_refuse_running_game(tmp_path, monkeypatch):
    from nadare.core import backends as core_backends
    from nadare.core import pairedmove, process
    from nadare.core.backends import Status

    cfg, _old_home, _install_dir, _prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux_lib, keep_install_in_place=True
    )

    # 1. Holding OperationLock blocks pairedmove.execute() and makes finish_interrupted skip it.
    lock = process.OperationLock("silverpalace")
    lock.acquire()
    try:
        with pytest.raises(relocate.RelocateError, match="Another Nadare window"):
            pairedmove.execute(cfg, move)
        # Put a prepared journal on disk; finish_interrupted must skip while locked.
        pairedmove.begin_journal(cfg, move)
        notes = pairedmove.finish_interrupted(cfg)
        assert notes == []
        assert pairedmove.JOURNAL_KEY in cfg.profiles["silverpalace"]
    finally:
        lock.release()
    cfg.profiles["silverpalace"].pop(pairedmove.JOURNAL_KEY, None)
    cfg.save()

    # 2. Running game blocks pairedmove.execute() before touching files.
    class _RunningBackend:
        def status(self):
            return Status(state="installed", running=True)

    monkeypatch.setattr(core_backends, "create", lambda _name, _cfg: _RunningBackend())
    with pytest.raises(relocate.RelocateError, match="running"):
        pairedmove.execute(cfg, move)
    assert not move.prefix_path.exists()
    assert pairedmove.JOURNAL_KEY not in cfg.profiles["silverpalace"]


def test_same_device_rename_persists_added_library_on_disk(tmp_path, monkeypatch):
    from nadare.core import libraries, pairedmove

    cfg, _old_home, _install_dir, _prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)
    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux_lib, keep_install_in_place=True
    )
    pairedmove.execute(cfg, move)

    reloaded = Config.load(cfg.path)
    assert linux_lib.resolve() in libraries.library_roots(reloaded)


def test_phase3_verify_failure_rolls_back_staged_rename(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _old_home, install_dir, prefix_dir = _make_existing_game(tmp_path, monkeypatch)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)
    move = pairedmove.plan(
        cfg, "silverpalace", prefix_library=linux_lib, keep_install_in_place=True
    )
    real_verify = pairedmove._verify_unchanged
    calls = 0

    def fail_in_phase3(journal):
        nonlocal calls
        calls += 1
        if journal.get("phase") == "staged":
            return False
        return real_verify(journal)

    monkeypatch.setattr(pairedmove, "_verify_unchanged", fail_in_phase3)
    with pytest.raises(relocate.RelocateError, match="Verification failed"):
        pairedmove.execute(cfg, move)

    # Staged rename MUST be rolled back cleanly and journal cleared!
    assert (prefix_dir / "drive_c").is_dir()
    assert not move.prefix_path.exists()
    assert pairedmove.JOURNAL_KEY not in cfg.profiles["silverpalace"]
    assert (install_dir / "SilverPalaceClient.exe").is_file()


@pytest.mark.parametrize("rename", [True, False])
def test_stale_window_cannot_undo_a_committed_move(tmp_path, monkeypatch, rename):
    from nadare.core import pairedmove

    cfg, _, _, _ = _make_existing_game(tmp_path, monkeypatch, owned_prefix=False)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: rename)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    move_tree = relocate.move_tree
    windows = []

    def open_second_window(*args, **kwargs):
        result = move_tree(*args, **kwargs)
        windows.append(Config.load(cfg.path))
        return result

    monkeypatch.setattr(relocate, "move_tree", open_second_window)
    pairedmove.execute(cfg, move)
    save = move.prefix_path / "drive_c" / "progress"
    save.write_bytes(b"new save")
    pairedmove.finish_interrupted(windows[0])
    assert save.read_bytes() == b"new save"
    assert Config.load(cfg.path).profiles["silverpalace"]["prefix"] == str(move.prefix_path)


def test_crash_halfway_through_staged_rollback_resumes(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _, install, prefix = _make_existing_game(tmp_path, monkeypatch)
    left, right = tmp_path / "games", tmp_path / "linux"
    left.mkdir()
    right.mkdir()
    move = pairedmove.plan(cfg, "silverpalace", install_library=left, prefix_library=right)
    rollback = pairedmove._rollback_step

    def crash_after_first_undo(entry):
        assert rollback(entry)
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(pairedmove, "_verify_step_destination", lambda _: False)
        patch.setattr(pairedmove, "_rollback_step", crash_after_first_undo)
        with pytest.raises(SystemExit):
            pairedmove.execute(cfg, move)
    assert prefix.exists() and move.install_path.exists()
    pairedmove.finish_interrupted(Config.load(cfg.path))
    assert (install / "SilverPalaceClient.exe").is_file()
    assert (prefix / "drive_c").is_dir()
    after = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY not in after.profiles["silverpalace"]
    assert not pairedmove.finish_interrupted(after)


@pytest.mark.parametrize("fault", ["after_replace", "readback"])
def test_committed_config_never_points_to_rolled_back_files(tmp_path, monkeypatch, fault):
    from nadare.core import pairedmove

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    real_save = cfg.save
    committed = False

    def save_with_late_error():
        nonlocal committed
        if committed:
            raise OSError("drive unavailable")
        real_save()
        if cfg.profiles["silverpalace"]["prefix"] == str(move.prefix_path):
            committed = True
            if fault == "after_replace":
                raise OSError("after replace")

    monkeypatch.setattr(cfg, "save", save_with_late_error)
    if fault == "readback":
        monkeypatch.setattr(pairedmove, "_saved_config_matches", lambda *_: False)
    with pytest.raises((OSError, relocate.RelocateError)):
        pairedmove.execute(cfg, move)
    assert committed
    saved = Config.load(cfg.path).profiles["silverpalace"]
    assert (Path(saved["prefix"]) / "drive_c").is_dir()
    assert saved["prefix"] == cfg.profiles["silverpalace"]["prefix"]
    assert not prefix.exists()


@pytest.mark.parametrize("when", ["after_copy", "after_commit"])
def test_swapped_copy_never_authorizes_original_deletion(tmp_path, monkeypatch, when):
    import shutil

    from nadare.core import pairedmove

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    dst = move.prefix_path
    hook = "move_tree" if when == "after_copy" else "_saved_config_matches"
    module = relocate if when == "after_copy" else pairedmove
    original = getattr(module, hook)

    def replace_copy(*args, **kwargs):
        result = original(*args, **kwargs)
        elsewhere = tmp_path / "actual-copy"
        dst.rename(elsewhere)
        shutil.copytree(elsewhere, dst)
        data = dst / "system.reg"
        data.write_bytes(b"X" * data.stat().st_size)
        return result

    monkeypatch.setattr(module, hook, replace_copy)
    if when == "after_copy":
        with pytest.raises(relocate.RelocateError):
            pairedmove.execute(cfg, move)
    else:
        assert prefix in pairedmove.execute(cfg, move).kept_originals
    assert (prefix / "system.reg").read_bytes() == b"WINE REGISTRY\n"
    assert (dst / "system.reg").read_bytes().startswith(b"X")


@pytest.mark.parametrize("role", ["prefix", "install", "library"])
def test_plan_cannot_authorize_replaced_folder(tmp_path, monkeypatch, role):
    from nadare.core import pairedmove

    cfg, _, install, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    target = {"prefix": prefix, "install": install, "library": library}[role]
    target.rename(tmp_path / "original")
    target.mkdir()
    (target / "drive_c").mkdir()
    with pytest.raises(relocate.RelocateError):
        pairedmove.execute(cfg, move)
    assert not move.prefix_path.exists()
    assert list(target.iterdir()) == [target / "drive_c"]
    assert pairedmove.JOURNAL_KEY not in Config.load(cfg.path).profiles["silverpalace"]


def test_stale_plan_cannot_supersede_another_window(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _, _, _ = _make_existing_game(tmp_path, monkeypatch, owned_prefix=False)
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    stale = pairedmove.plan(cfg, "silverpalace", prefix_library=second)
    other = Config.load(cfg.path)
    move = pairedmove.plan(other, "silverpalace", prefix_library=first)
    pairedmove.execute(other, move)
    with pytest.raises(relocate.RelocateError):
        pairedmove.execute(cfg, stale)
    assert Config.load(cfg.path).profiles["silverpalace"]["prefix"] == str(move.prefix_path)
    assert not stale.prefix_path.exists()


def test_failed_destination_stamp_cannot_commit_unproven_move(tmp_path, monkeypatch):
    from nadare.core import pairedmove

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    monkeypatch.setattr(pairedstorage, "stamp_half", lambda *_: None)
    with pytest.raises(relocate.RelocateError):
        pairedmove.execute(cfg, move)
    assert (prefix / "drive_c").is_dir()
    assert Config.load(cfg.path).profiles["silverpalace"]["prefix"] == str(prefix)


@pytest.mark.parametrize("damage", ["final", "source", "invalid_source", "ownership"])
def test_recovery_rejects_mismatched_final_path(tmp_path, monkeypatch, damage):
    from nadare.core import pairedmove

    cfg, _, _, _ = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    journal = pairedmove.begin_journal(cfg, move)
    step = move.steps[0]
    step.destination.parent.mkdir(parents=True)
    step.source.rename(step.destination)
    journal["steps"][0].update(method="rename", done=True)
    journal["phase"] = "staged"
    unrelated = tmp_path / "foreign"
    unrelated.mkdir()
    if damage == "final":
        journal["final"]["prefix_path"] = str(unrelated)
    elif damage == "ownership":
        journal["final"]["prefix_owned"] = False
    elif damage == "source":
        journal["phase"] = "moving"
        journal["steps"][0].update(method=None, done=False, source=str(unrelated / "other"))
    else:
        journal["steps"][0]["source"] = 123
    cfg.save()
    pairedmove.finish_interrupted(Config.load(cfg.path))
    assert pairedmove.JOURNAL_KEY in Config.load(cfg.path).profiles["silverpalace"]
    assert not list(unrelated.iterdir())
    assert (step.destination / "drive_c").is_dir()


@pytest.mark.parametrize("absent", ["source", "destination", "mount_list"])
def test_partial_recovery_waits_for_both_drives_and_mount_list(tmp_path, monkeypatch, absent):
    from nadare.core import pairedmove, removal

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    partial = move.prefix_path.with_name(move.prefix_path.name + relocate.PARTIAL_SUFFIX)

    def power_cut(src, dst, *_args):
        (dst / "partial").write_bytes(b"partial")
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(relocate, "_same_device", lambda *_: False)
        patch.setattr(relocate, "_copy", power_cut)
        patch.setattr(pairedmove, "_rollback_step", lambda _: False)
        with pytest.raises(SystemExit):
            pairedmove.execute(cfg, move)

    drive = prefix if absent == "source" else library
    offline = tmp_path / "offline"
    with monkeypatch.context() as patch:
        if absent == "mount_list":
            patch.setattr(removal, "_mountinfo_points", lambda: None)
        else:
            drive.rename(offline)
        pairedmove.finish_interrupted(Config.load(cfg.path))
        if absent != "mount_list":
            offline.rename(drive)
    assert (partial / "partial").read_bytes() == b"partial"
    retry = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY in retry.profiles["silverpalace"]
    pairedmove.finish_interrupted(retry)
    assert not partial.exists()
    assert (prefix / "drive_c").is_dir()
    assert pairedmove.JOURNAL_KEY not in Config.load(cfg.path).profiles["silverpalace"]


def test_copy_never_truncates_checkpoint_marker(tmp_path, monkeypatch):
    from nadare.core import folderproof, pairedmove

    cfg, _, _, _ = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)

    def watch_open(path, mode):
        if Path(path).name == folderproof.marker_name("move") and "w" in mode:
            pytest.fail("crash after truncating this marker would lose the checkpoint")
        return open(path, mode)

    monkeypatch.setattr(relocate, "open", watch_open, raising=False)
    assert pairedmove.execute(cfg, move).committed


def test_live_partial_cleanup_also_requires_mount_list(tmp_path, monkeypatch):
    from nadare.core import pairedmove, removal

    cfg, _, _, _ = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)

    def stop(*_):
        raise relocate.RelocateError("interrupted")

    monkeypatch.setattr(relocate, "_copy", stop)
    monkeypatch.setattr(removal, "_mountinfo_points", lambda: None)
    with pytest.raises(relocate.RelocateError, match="interrupted"):
        pairedmove.execute(cfg, move)
    assert move.prefix_path.with_name("prefix" + relocate.PARTIAL_SUFFIX).is_dir()
    assert pairedmove.JOURNAL_KEY in Config.load(cfg.path).profiles["silverpalace"]


@pytest.mark.parametrize("swap", ["before_scan", "after_scan", "legacy", "busy", "intact"])
def test_restart_cleanup_requires_the_committed_copy(tmp_path, monkeypatch, swap):
    import shutil

    from nadare.core import libraries, pairedmove
    from nadare.gui.settings_parts import move as move_ui

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)

    def interrupt(*_args, **_kwargs):
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(relocate, "remove_original", interrupt)
        with pytest.raises(SystemExit):
            pairedmove.execute(cfg, move)

    # #2517 Restart after config commit, before the original was removed.
    restarted = Config.load(cfg.path)
    libraries.backfill(restarted)
    expected = [("silverpalace", prefix, move.prefix_path)]
    assert relocate.pending_originals(restarted) == expected
    jobs = []
    monkeypatch.setattr(move_ui, "_tell_kept", lambda *_: None)
    monkeypatch.setattr(move_ui.QThreadPool, "start", lambda _pool, job: jobs.append(job))
    if swap == "legacy":
        # #2517 Older pending records lack a destination proof.
        profile = restarted.profiles["silverpalace"]
        profile[relocate.PENDING_ORIGINALS][0] = profile[relocate.PENDING_ORIGINALS][0][:5]
        assert not relocate.pending_originals(restarted)
        return
    if swap != "before_scan":
        move_ui.remove_original_quietly(restarted, *expected[0])
    if swap == "busy":
        from nadare.core import process

        with process.OperationLock("silverpalace"):
            jobs[0].run()
        assert (prefix / "system.reg").is_file()
        return
    if swap == "intact":
        jobs[0].run()
        assert not prefix.exists()
        assert (move.prefix_path / "system.reg").read_bytes() == b"WINE REGISTRY\n"
        assert not relocate.pending_originals(Config.load(cfg.path))
        return

    dst = move.prefix_path
    real = tmp_path / "actual-copy"
    dst.rename(real)
    shutil.copytree(real, dst)
    data = dst / "system.reg"
    data.write_bytes(b"X" * data.stat().st_size)
    if swap == "before_scan":
        for pending in relocate.pending_originals(restarted):
            move_ui.remove_original_quietly(restarted, *pending)
    for job in jobs:
        job.run()
    assert (prefix / "system.reg").read_bytes() == b"WINE REGISTRY\n"
    assert not relocate.pending_originals(restarted)
    if swap == "after_scan":
        assert len(jobs) == 1
    else:
        dst.rename(tmp_path / "replacement")
        real.rename(dst)
        assert relocate.pending_originals(restarted) == expected


@pytest.mark.parametrize("staged", [True, False])
def test_interrupted_copy_rollback_preserves_marker_until_cleanup(tmp_path, monkeypatch, staged):
    from nadare.core import folderproof, pairedmove, removal

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    target = move.prefix_path
    if not staged:
        target = target.with_name(target.name + relocate.PARTIAL_SUFFIX)

    def stop_copy(src, dst, *_args):
        (dst / "drive_c").mkdir()
        (dst / "system.reg").write_bytes(b"partial")
        raise relocate.RelocateError("stopped")

    # #2517 A nested mount prevents finishing rollback. The surviving files must
    # still be identifiable on restart, and a staged copy must never be committed.
    with monkeypatch.context() as patch:
        if not staged:
            patch.setattr(relocate, "_copy", stop_copy)
        patch.setattr(pairedmove, "_verify_step_destination", lambda _: False)
        patch.setattr(removal, "_mountinfo_points", lambda: frozenset({str(target / "drive_c")}))
        with pytest.raises(relocate.RelocateError):
            pairedmove.execute(cfg, move)
        assert (target / "drive_c").is_dir()
        assert not (target / "system.reg").exists()
        assert (target / folderproof.marker_name("move")).is_file()
        pairedmove.finish_interrupted(Config.load(cfg.path))
        assert pairedmove.JOURNAL_KEY in Config.load(cfg.path).profiles["silverpalace"]

    pairedmove.finish_interrupted(Config.load(cfg.path))
    after = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY not in after.profiles["silverpalace"]
    assert after.profiles["silverpalace"]["prefix"] == str(prefix)
    assert (prefix / "system.reg").read_bytes() == b"WINE REGISTRY\n"
    assert not target.exists()
    assert not pairedmove.finish_interrupted(after)


def test_rollback_rechecks_the_folder_opened_for_deletion(tmp_path, monkeypatch):
    from nadare.core import folderproof, pairedmove

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    matches = folderproof.matches

    def swap_after_check(target, role, proof):
        verified = matches(target, role, proof)
        if verified and target == move.prefix_path and role == "move":
            target.rename(tmp_path / "staged")
            target.mkdir()
            (target / "other").write_bytes(b"keep")
        return verified

    def start_rollback(_entry):
        monkeypatch.setattr(folderproof, "matches", swap_after_check)
        return False

    monkeypatch.setattr(pairedmove, "_verify_step_destination", start_rollback)
    with pytest.raises(relocate.RelocateError):
        pairedmove.execute(cfg, move)
    assert (move.prefix_path / "other").read_bytes() == b"keep"
    assert (prefix / "system.reg").is_file()
    assert pairedmove.JOURNAL_KEY in Config.load(cfg.path).profiles["silverpalace"]


@pytest.mark.parametrize("side", ["original", "copy"])
def test_cleanup_rechecks_after_slow_sync(tmp_path, monkeypatch, side):
    from nadare.core import pairedmove

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    target = prefix if side == "original" else move.prefix_path
    saved = tmp_path / "aside"

    def swap_during_sync():
        # #2517 The final disk flush follows the long comparison of both trees.
        if not saved.exists() and Config.load(cfg.path).profiles["silverpalace"]["prefix"] == str(
            move.prefix_path
        ):
            target.rename(saved)
            target.mkdir()
            (target / "unrelated").write_bytes(b"keep")

    monkeypatch.setattr(relocate.os, "sync", swap_during_sync)
    result = pairedmove.execute(cfg, move)
    assert saved.is_dir()
    assert (target / "unrelated").read_bytes() == b"keep"
    assert prefix in result.kept_originals
    if side == "copy":
        assert (prefix / "system.reg").is_file()


def test_pending_cleanup_cannot_mark_a_substitute_original(tmp_path, monkeypatch):
    import shutil

    from nadare.core import folderproof, pairedmove

    cfg, _, _, prefix = _make_existing_game(tmp_path, monkeypatch)
    library = tmp_path / "linux"
    library.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda *_: False)
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=library)
    original = tmp_path / "original"
    stamp = folderproof.try_stamp

    def swap_at_stamp(path, role, **kwargs):
        if path == prefix and role == "original":
            prefix.rename(original)
            shutil.copytree(original, prefix)
        return stamp(path, role, **kwargs)

    monkeypatch.setattr(folderproof, "try_stamp", swap_at_stamp)
    result = pairedmove.execute(cfg, move)
    assert prefix in result.kept_originals
    assert (original / "system.reg").is_file()
    assert not relocate.pending_originals(Config.load(cfg.path))


def _killed_before_partial_proof(tmp_path, monkeypatch, fill):
    """A Move stopped after its partial folder was made, before the journal recorded it."""
    from nadare.core import pairedmove

    cfg, _home, _install, prefix = _make_existing_game(tmp_path, monkeypatch)
    lib = tmp_path / "linux_lib"
    lib.mkdir()
    move = pairedmove.plan(cfg, "silverpalace", prefix_library=lib, keep_install_in_place=True)
    journal = pairedmove.begin_journal(cfg, move)
    journal["phase"] = "moving"
    pairedmove._save_journal(cfg, move.name, journal)
    partial = move.prefix_path.with_name(move.prefix_path.name + relocate.PARTIAL_SUFFIX)
    partial.mkdir(parents=True)
    fill(partial, journal["steps"][0]["source_proof"]["token"])
    return pairedmove, cfg, lib, prefix, partial


@pytest.mark.parametrize("stopped", ["empty", "marker half written", "marker written"])
def test_move_killed_before_its_partial_is_recorded_can_be_retried(tmp_path, monkeypatch, stopped):
    def fill(partial, token):
        if stopped == "marker half written":
            (partial / ".nadare-proof-move.0123abcd.tmp").write_bytes(b"")
        elif stopped == "marker written":
            (partial / ".nadare-proof-move").write_text(token + "\n", encoding="ascii")

    pairedmove, cfg, lib, prefix, partial = _killed_before_partial_proof(
        tmp_path, monkeypatch, fill
    )
    after = Config.load(cfg.path)
    assert pairedmove.finish_interrupted(after)

    assert not partial.exists()
    assert (prefix / "system.reg").is_file()
    after = Config.load(cfg.path)
    assert pairedmove.JOURNAL_KEY not in after.profiles["silverpalace"]
    again = pairedmove.plan(after, "silverpalace", prefix_library=lib, keep_install_in_place=True)
    assert pairedmove.execute(after, again).committed is True


@pytest.mark.parametrize("extra", ["file", "folder", "other token", "link"])
def test_unrecorded_partial_with_anything_else_in_it_is_kept(tmp_path, monkeypatch, extra):
    def fill(partial, token):
        marker = partial / ".nadare-proof-move"
        marker.write_text(("0" * 32 if extra == "other token" else token) + "\n", encoding="ascii")
        if extra == "file":
            (partial / "save.dat").write_bytes(b"keep")
        elif extra == "folder":
            (partial / "Saved").mkdir()
        elif extra == "link":
            (partial / "Saved").symlink_to(tmp_path)

    pairedmove, cfg, _lib, prefix, partial = _killed_before_partial_proof(
        tmp_path, monkeypatch, fill
    )
    before = sorted(os.listdir(partial))
    pairedmove.finish_interrupted(Config.load(cfg.path))

    assert sorted(os.listdir(partial)) == before
    assert (prefix / "system.reg").is_file()
    assert pairedmove.JOURNAL_KEY in Config.load(cfg.path).profiles["silverpalace"]
