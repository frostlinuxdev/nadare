# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2517 step 5: uninstall, profile data, uninstall-all, rebuild, repair guards."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from nadare.backends import direct
from nadare.core import (
    libraries,
    pairedstorage,
    paths,
    prefixmove,
    removal,
    storage,
    uninstall_all,
)
from nadare.core.backends import BackendError, BackendNotInstalled
from nadare.core.config import Config
from tests._backend_helpers import make_context


def _setup_paired(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str = "silverpalace",
    kind: str = "direct-silverpalace",
    install_owned: bool = True,
    prefix_owned: bool = True,
    prefix_in_default: bool = True,
    stamp: bool = True,
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    monkeypatch.setattr(removal, "_running_problem", lambda c, n: None)

    install_home = tmp_path / "ntfs" / "Nadare" / "Silver Palace"
    install_dir = install_home / "install"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"game-data")

    if prefix_in_default:
        prefix_home = paths.profiles_dir() / name
    else:
        prefix_home = tmp_path / "linux_lib" / "Nadare" / "Silver Palace"
    prefix_dir = prefix_home / "prefix"
    (prefix_dir / "drive_c" / "users").mkdir(parents=True)
    (prefix_dir / "system.reg").write_text("reg\n", encoding="utf-8")

    cfg = Config.load(paths.config_dir() / "config.json")
    maker = libraries.install_id(cfg)
    pair_id = pairedstorage.new_pair_id()
    owned_trees: list[str] = []
    owned_paths: dict[str, str] = {}
    owned_dirs: list[str] = []
    if install_owned:
        owned_trees.append("install_dir")
        owned_paths["install_dir"] = str(install_dir.resolve())
        owned_dirs.append(str(install_home))
    if prefix_owned:
        owned_trees.append("prefix")
        owned_paths["prefix"] = str(prefix_dir.resolve())
        owned_dirs.append(str(prefix_home))
    layout = pairedstorage.build_layout(
        pair_id=pair_id,
        install_path=install_dir,
        install_folder=install_home if install_owned else None,
        install_owned=install_owned,
        prefix_path=prefix_dir,
        prefix_folder=prefix_home if prefix_owned else None,
        prefix_owned=prefix_owned,
    )
    values = {
        "backend": kind,
        "title": "Silver Palace",
        "install_dir": str(install_dir),
        "prefix": str(prefix_dir),
        storage.INSTALLED_PATHS_KEY: {
            "install_dir": str(install_dir),
            "prefix": str(prefix_dir),
        },
        pairedstorage.LAYOUT_KEY: layout,
    }
    if owned_trees:
        values["owned_trees"] = owned_trees
        values["owned_paths"] = owned_paths
    if owned_dirs:
        values["owned_dirs"] = owned_dirs
    cfg.add_profile(name, **values)
    if stamp:
        pairedstorage.stamp_present_halves(cfg.profiles[name])
    cfg.save()
    libraries.record_new_game(cfg.profiles[name], name, maker=maker)
    return cfg, install_home, install_dir, prefix_home, prefix_dir


def test_uninstall_deletes_both_owned_halves_and_tidies_both_wrappers(tmp_path, monkeypatch):
    cfg, install_home, install_dir, prefix_home, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=False
    )
    trees = {t.key: t for t in removal.removable_trees(cfg, "silverpalace")}
    assert trees["install_dir"].safe is True
    assert trees["prefix"].safe is True

    result = removal.remove_game(
        cfg,
        "silverpalace",
        delete_data=True,
        delete_trees=["install_dir", "prefix"],
        applications_dir=tmp_path / "apps",
        desktop_dir=tmp_path / "desk",
    )
    assert not result.refused
    assert not result.profile_kept
    assert not install_dir.exists()
    assert not prefix_dir.exists()
    # Both wrapper folders (with lone schema-2 manifests) were tidied cleanly.
    assert not install_home.exists()
    assert not prefix_home.exists()


def test_uninstall_respects_per_half_ownership(tmp_path, monkeypatch):
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, install_owned=False, prefix_owned=True, prefix_in_default=False
    )
    trees = {t.key: t for t in removal.removable_trees(cfg, "silverpalace")}
    assert trees["install_dir"].safe is False
    assert trees["prefix"].safe is True

    result = removal.remove_game(
        cfg,
        "silverpalace",
        delete_trees=["prefix"],
        applications_dir=tmp_path / "apps",
        desktop_dir=tmp_path / "desk",
    )
    assert not result.refused
    assert not result.profile_kept
    assert not prefix_dir.exists()
    assert install_dir.is_dir()  # unowned game files stay intact


@pytest.mark.parametrize("absent", ["install", "prefix"])
def test_uninstall_and_profile_data_with_either_drive_absent(tmp_path, monkeypatch, absent):
    cfg, _ih, install_dir, prefix_home, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=True
    )
    # Put extra profile data file next to prefix inside profiles/<name>.
    (prefix_home / "state.json").write_text("{}", encoding="utf-8")

    # Simulate the absent drive by removing the chosen half.
    if absent == "install":
        shutil.rmtree(install_dir)
    else:
        shutil.rmtree(prefix_dir)

    # Normal remove (allow_missing_storage=False) must refuse and touch NOTHING.
    refused = removal.remove_game(
        cfg,
        "silverpalace",
        delete_data=True,
        delete_trees=["install_dir", "prefix"],
        applications_dir=tmp_path / "apps",
        desktop_dir=tmp_path / "desk",
    )
    assert refused.refused is True
    assert refused.profile_kept is True
    assert "silverpalace" in cfg.profiles
    if absent == "install":
        assert (prefix_dir / "drive_c").is_dir()
    else:
        assert (install_dir / "SilverPalaceClient.exe").is_file()

    # Explicit override (Remove anyway, delete_data=True, delete_trees=()) removes profile data
    # while KEEPING unticked folders in profiles/<name> for both absent-install and absent-prefix!
    explicit = removal.remove_game(
        cfg,
        "silverpalace",
        delete_data=True,
        delete_trees=(),
        allow_missing_storage=True,
        applications_dir=tmp_path / "apps",
        desktop_dir=tmp_path / "desk",
    )
    assert not explicit.profile_kept
    assert not (prefix_home / "state.json").exists()
    if absent == "install":
        assert (prefix_dir / "drive_c").is_dir()  # saves in default prefix survived!
    else:
        assert (install_dir / "SilverPalaceClient.exe").is_file()


def test_removal_tree_safety_rejects_empty_mount_and_replaced_partner(tmp_path, monkeypatch):
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=True
    )
    # 1. Empty mount point at install_dir (NTFS unplugged): both install_dir and prefix unsafe!
    for child in list(install_dir.iterdir()):
        child.unlink()
    monkeypatch.setattr(storage, "_drive_looks_gone", lambda p: p == install_dir)
    safe_inst, why_inst = removal.tree_safety(cfg.profiles, "silverpalace", install_dir)
    safe_pref, why_pref = removal.tree_safety(cfg.profiles, "silverpalace", prefix_dir)
    assert safe_inst is False and "missing" in why_inst.lower()
    assert safe_pref is False and "missing" in why_pref.lower()
    trees = {t.key: t for t in removal.removable_trees(cfg, "silverpalace")}
    assert trees["install_dir"].safe is False
    assert trees["prefix"].safe is False

    # 2. Replaced install_dir: prefix must also be marked unsafe for removal!
    cfg2, _ih2, install_dir2, _ph2, prefix_dir2 = _setup_paired(
        tmp_path / "replaced", monkeypatch, prefix_in_default=True
    )
    other = tmp_path / "impostor"
    other.mkdir()
    (other / "data.bin").write_bytes(b"other")
    install_dir2.rename(tmp_path / "orig_inst2")
    other.rename(install_dir2)
    trees2 = {t.key: t for t in removal.removable_trees(cfg2, "silverpalace")}
    assert trees2["install_dir"].safe is False
    assert trees2["prefix"].safe is False
    assert trees2["prefix"].reason == trees2["install_dir"].reason
    assert trees2["prefix"].reason.startswith("Folder was replaced")


def test_regular_file_replacing_half_blocks_partner_removal(tmp_path, monkeypatch):
    cfg, _ih, install, _ph, prefix = _setup_paired(tmp_path, monkeypatch)
    install.rename(tmp_path / "original")
    install.write_bytes(b"replacement")
    result = removal.remove_game(
        cfg, "silverpalace", delete_trees=["prefix"], allow_missing_storage=True,
        applications_dir=tmp_path / "apps", desktop_dir=tmp_path / "desk",
    )
    assert (prefix / "system.reg").is_file()
    assert result.profile_kept and not result.trees_removed
    problem = storage.check_profile_storage(cfg.profiles["silverpalace"])
    assert problem is not None and problem.reason == "replaced_folder"


def test_successful_prefix_rebuild_restamps_and_stays_healthy(tmp_path, monkeypatch):
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=True
    )
    old_proof = dict(
        cfg.profiles["silverpalace"][pairedstorage.LAYOUT_KEY]["halves"]["prefix"]["proof"]
    )
    ctx = make_context(tmp_path, "direct-silverpalace", cfg.profiles["silverpalace"])
    ctx.config = cfg
    ctx.name = "silverpalace"
    ctx.profile = cfg.profiles["silverpalace"]
    backend = direct.SilverPalaceBackend(ctx)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda **kw: None)

    def fake_ensure_prefix() -> bool:
        (prefix_dir / "drive_c").mkdir(parents=True, exist_ok=True)
        return True

    monkeypatch.setattr(backend, "_ensure_prefix", fake_ensure_prefix)
    # #2517 A restart after the journal clears must already find the new proof on disk.
    end_rebuild = prefixmove.end_rebuild

    def check_saved_prefix(ctx, backup, *, kept):
        end_rebuild(ctx, backup, kept=kept)
        saved = Config.load(cfg.path).profiles["silverpalace"]
        assert prefixmove.REBUILD_KEY not in saved
        assert storage.check_profile_storage(saved) is None

    monkeypatch.setattr(prefixmove, "end_rebuild", check_saved_prefix)
    backend.remake_prefix()

    # Prefix half must be re-stamped with a new proof matching the newly built prefix.
    new_proof = cfg.profiles["silverpalace"][pairedstorage.LAYOUT_KEY]["halves"]["prefix"]["proof"]
    assert new_proof != old_proof
    assert (
        storage.check_profile_storage(
            cfg.profiles["silverpalace"], install_dir=install_dir, prefix=prefix_dir
        )
        is None
    )
    st = backend.status()
    assert st.data.get("storage_reason") != "replaced_folder"
    assert not st.data.get("storage_missing")


def test_unmarkable_rebuilt_prefix_rolls_back_to_verified_prefix(tmp_path, monkeypatch):
    cfg, _ih, _install, _ph, prefix = _setup_paired(tmp_path, monkeypatch)
    profile = cfg.profiles["silverpalace"]
    ctx = make_context(tmp_path, "direct-silverpalace", profile)
    ctx.config, ctx.name, ctx.profile = cfg, "silverpalace", profile
    backend = direct.SilverPalaceBackend(ctx)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda **kw: None)

    def create_prefix() -> bool:
        (prefix / "drive_c").mkdir(parents=True)
        return True

    monkeypatch.setattr(backend, "_ensure_prefix", create_prefix)
    monkeypatch.setattr(pairedstorage, "stamp_half", lambda _path: None)
    with pytest.raises(BackendError):
        backend.remake_prefix()
    saved = Config.load(cfg.path).profiles["silverpalace"]
    assert prefixmove.REBUILD_KEY not in saved
    assert (prefix / "system.reg").read_text() == "reg\n"
    assert pairedstorage.verify_half_proof(pairedstorage.active_layout(saved).prefix)


@pytest.mark.parametrize("absent", ["install", "prefix"])
def test_uninstall_all_stops_safely_when_either_drive_absent(tmp_path, monkeypatch, absent):
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=True
    )
    if absent == "install":
        shutil.rmtree(install_dir)
    else:
        shutil.rmtree(prefix_dir)

    report = uninstall_all.run(
        cfg,
        games=True,
        applications_dir=tmp_path / "apps",
        desktop_dir=tmp_path / "desk",
    )
    assert "silverpalace" not in report.profiles_removed
    assert report.removed == []  # Nadare's own folders were NOT deleted!
    assert paths.config_dir().is_dir()
    if absent == "install":
        assert (prefix_dir / "drive_c").is_dir()
    else:
        assert (install_dir / "SilverPalaceClient.exe").is_file()


def test_uninstall_all_keeps_paired_halves_when_games_false(tmp_path, monkeypatch):
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=True
    )
    report = uninstall_all.run(
        cfg,
        games=False,
        applications_dir=tmp_path / "apps",
        desktop_dir=tmp_path / "desk",
    )
    assert report.profiles_removed == ["silverpalace"]
    assert (install_dir / "SilverPalaceClient.exe").is_file()
    assert (prefix_dir / "drive_c").is_dir()


@pytest.mark.parametrize("absent", ["install", "prefix"])
def test_prefix_rebuild_refuses_when_either_drive_absent(tmp_path, monkeypatch, absent):
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=True
    )
    if absent == "install":
        shutil.rmtree(install_dir)
    else:
        shutil.rmtree(prefix_dir)

    ctx = make_context(tmp_path, "direct-silverpalace", cfg.profiles["silverpalace"])
    backend = direct.SilverPalaceBackend(ctx)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda **kw: pytest.fail("ran runner"))
    with pytest.raises(BackendError, match="Folder missing"):
        backend.remake_prefix()
    if absent == "install":
        assert (prefix_dir / "drive_c").is_dir()  # prefix was NOT moved aside


def test_prefix_rebuild_rollback_and_backup_retention_with_drive_absent(tmp_path, monkeypatch):
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path, monkeypatch, prefix_in_default=True
    )
    ctx = make_context(tmp_path, "direct-silverpalace", cfg.profiles["silverpalace"])
    ctx.config = cfg
    ctx.name = "silverpalace"
    ctx.profile = cfg.profiles["silverpalace"]
    backend = direct.SilverPalaceBackend(ctx)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda **kw: None)
    def boom():
        raise BackendError("boom")

    monkeypatch.setattr(backend, "_ensure_prefix", boom)

    # Failed rebuild rolls back prefix and leaves NTFS install untouched.
    with pytest.raises(BackendError, match="boom"):
        backend.remake_prefix()
    assert (prefix_dir / "drive_c").is_dir()
    assert (install_dir / "SilverPalaceClient.exe").is_file()

    # Interrupted rebuild with NTFS absent still recovers the Linux prefix safely.
    backup = prefixmove.begin_rebuild(ctx, prefix_dir, [install_dir])
    assert backup.is_dir() and not prefix_dir.exists()
    hidden_ntfs = tmp_path / "hidden_ntfs"
    install_dir.rename(hidden_ntfs)
    notes = prefixmove.finish_interrupted_rebuilds(cfg)
    assert any("put back" in n.lower() for n in notes)
    assert (prefix_dir / "drive_c").is_dir()
    hidden_ntfs.rename(install_dir)

    # Backup retention: if a backup's drive is absent, delete_backup refuses and keeps the record.
    missing_backup = str(prefix_dir.parent / "prefix.broken-20261217-010203")
    cfg.profiles["silverpalace"]["prefix_backups"] = [missing_backup]
    cfg.save()
    with pytest.raises(prefixmove.PrefixMoveError):
        prefixmove.delete_backup(cfg, "silverpalace", missing_backup)
    assert missing_backup in cfg.profiles["silverpalace"]["prefix_backups"]


def test_repair_never_downloads_into_empty_mount_or_creates_replacement_half(tmp_path, monkeypatch):
    # 1. Paired profile: empty install_dir mount point (even without installed_paths!) must stop.
    cfg, _ih, install_dir, _ph, prefix_dir = _setup_paired(
        tmp_path / "paired_empty_install", monkeypatch, stamp=False
    )
    (install_dir / "SilverPalaceClient.exe").unlink()  # now an empty mount point
    prof = dict(cfg.profiles["silverpalace"])
    prof.pop(storage.INSTALLED_PATHS_KEY, None)
    backend = direct.SilverPalaceBackend(make_context(tmp_path, "direct-silverpalace", prof))
    monkeypatch.setattr(backend, "_sync_direct", lambda: pytest.fail("downloaded into empty mount"))
    with pytest.raises((BackendError, BackendNotInstalled)):
        backend.repair()
    assert not list(install_dir.iterdir())

    # 2. Paired profile: missing/empty prefix half while install_dir exists must stop Repair
    #    and never create a replacement prefix.
    cfg2, _ih2, install_dir2, _ph2, prefix_dir2 = _setup_paired(
        tmp_path / "paired_missing_prefix", monkeypatch, stamp=False
    )
    shutil.rmtree(prefix_dir2)
    prof2 = dict(cfg2.profiles["silverpalace"])
    prof2.pop(storage.INSTALLED_PATHS_KEY, None)
    backend2 = direct.SilverPalaceBackend(make_context(tmp_path, "direct-silverpalace", prof2))
    monkeypatch.setattr(backend2, "_sync_direct", lambda: pytest.fail("repaired without prefix"))
    with pytest.raises(BackendError):
        backend2.repair()
    assert not prefix_dir2.exists()

    # 3. Manual non-paired layout (no storage_layout, no installed_paths): Repair into empty
    #    mount point for both WineGameBackend and R1999Backend must stop!
    empty_mount = tmp_path / "manual_empty_mount"
    empty_mount.mkdir()
    monkeypatch.setattr(storage, "_drive_looks_gone", lambda p: Path(p) == empty_mount)
    manual_prefix = tmp_path / "manual_prefix"
    (manual_prefix / "drive_c").mkdir(parents=True)
    for cls in (direct.BrownDust2Backend, direct.R1999Backend):
        b = cls(
            make_context(
                tmp_path,
                cls.kind,
                {"install_dir": str(empty_mount), "prefix": str(manual_prefix)},
            )
        )
        monkeypatch.setattr(b, "_sync_direct", lambda: pytest.fail("downloaded into empty mount"))
        with pytest.raises((BackendError, BackendNotInstalled)):
            b.repair()
        assert not list(empty_mount.iterdir())


def test_damaged_proof_does_not_authorize_uninstall(tmp_path, monkeypatch):
    cfg, _, install, _, prefix = _setup_paired(tmp_path, monkeypatch)
    profile = cfg.profiles["silverpalace"]
    profile[pairedstorage.LAYOUT_KEY]["halves"]["install"]["proof"]["id"] = []
    cfg.save()
    install.rename(tmp_path / "original")
    install.mkdir()
    unrelated = install / "unrelated"
    unrelated.write_bytes(b"keep")
    result = removal.remove_game(
        cfg, "silverpalace", delete_trees=["install_dir", "prefix"],
        applications_dir=tmp_path / "apps", desktop_dir=tmp_path / "desk",
    )
    assert unrelated.read_bytes() == b"keep"
    assert (prefix / "system.reg").is_file()
    assert result.profile_kept and not result.trees_removed
