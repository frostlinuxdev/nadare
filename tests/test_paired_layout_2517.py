# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2517 step 1: trusted pair ID, versioned layout, per-half ownership, downgrade."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nadare.core import folderproof, gamefolders, importmove, libraries, location, paths, relink
from nadare.core.config import Config


def _make_paired_profile(
    tmp_path: Path,
    *,
    name: str = "silverpalace",
    kind: str = "direct-silverpalace",
    install_owned: bool = True,
    prefix_owned: bool = True,
    prefix_in_default: bool = True,
    create_dirs: bool = True,
) -> tuple[Config, dict, Path, Path, Path, Path]:
    from nadare.core import pairedstorage

    ntfs_lib = tmp_path / "ntfs"
    install_home = ntfs_lib / "Nadare" / "Silver Palace"
    install_dir = install_home / "install"
    if prefix_in_default:
        prefix_home = paths.profiles_dir() / name
    else:
        prefix_home = tmp_path / "linux_lib" / "Nadare" / "Silver Palace"
    prefix_dir = prefix_home / "prefix"

    if create_dirs:
        install_dir.mkdir(parents=True, exist_ok=True)
        (prefix_dir / "drive_c").mkdir(parents=True, exist_ok=True)

    cfg = Config.load(tmp_path / "config.json")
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
        pairedstorage.LAYOUT_KEY: layout,
    }
    if owned_trees:
        values["owned_trees"] = owned_trees
        values["owned_paths"] = owned_paths
    if owned_dirs:
        values["owned_dirs"] = owned_dirs
    cfg.add_profile(name, **values)
    return cfg, cfg.profiles[name], install_home, install_dir, prefix_home, prefix_dir


def test_pair_id_generation_and_validation():
    from nadare.core import pairedstorage

    first = pairedstorage.new_pair_id()
    second = pairedstorage.new_pair_id()
    assert first != second
    assert pairedstorage.valid_pair_id(first)
    assert pairedstorage.valid_pair_id(second)
    for bad in ("", None, 123, "abc", "g" * 32, first.upper(), first + "0", first[:-1] + "\x00"):
        assert not pairedstorage.valid_pair_id(bad)


def test_versioned_layout_roundtrip_and_per_half_ownership(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg, profile, install_home, install_dir, prefix_home, prefix_dir = _make_paired_profile(
        tmp_path, install_owned=True, prefix_owned=True
    )
    cfg.save()
    reloaded = Config.load(cfg.path)
    layout = pairedstorage.active_layout(reloaded.profiles["silverpalace"])
    assert layout is not None
    assert layout.schema == pairedstorage.LAYOUT_SCHEMA
    assert pairedstorage.valid_pair_id(layout.pair_id)
    assert layout.install.role == "install"
    assert layout.install.key == "install_dir"
    assert layout.install.path == install_dir.resolve()
    assert layout.install.folder == install_home.resolve()
    assert layout.install.owned is True
    assert layout.prefix.role == "prefix"
    assert layout.prefix.key == "prefix"
    assert layout.prefix.path == prefix_dir.resolve()
    assert layout.prefix.folder == prefix_home.resolve()
    assert layout.prefix.owned is True


def test_legacy_and_imported_halves_stay_unowned_unless_proven(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg, profile, _ih, install_dir, _ph, prefix_dir = _make_paired_profile(
        tmp_path, install_owned=False, prefix_owned=True
    )
    # Missing owned_trees/owned_paths keeps install unowned even if storage_layout claims it.
    profile[pairedstorage.LAYOUT_KEY]["halves"]["install"]["owned"] = True
    layout = pairedstorage.active_layout(profile)
    assert layout is not None
    assert layout.install.owned is False
    assert layout.prefix.owned is True

    # Reverse: owned install, unowned prefix.
    cfg2, profile2, *_ = _make_paired_profile(
        tmp_path / "case2", install_owned=True, prefix_owned=False
    )
    profile2[pairedstorage.LAYOUT_KEY]["halves"]["prefix"]["owned"] = True
    layout2 = pairedstorage.active_layout(profile2)
    assert layout2 is not None
    assert layout2.install.owned is True
    assert layout2.prefix.owned is False


def test_drifted_or_damaged_layout_is_rejected(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    _cfg, profile, _ih, install_dir, _ph, prefix_dir = _make_paired_profile(tmp_path)
    assert pairedstorage.active_layout(profile) is not None

    # Simulating an older Nadare or hand-edit changing install_dir invalidates active_layout.
    drifted = dict(profile)
    drifted["install_dir"] = str(tmp_path / "other" / "install")
    assert pairedstorage.active_layout(drifted) is None

    # Unknown schema is rejected.
    bad_schema = dict(profile)
    bad_schema[pairedstorage.LAYOUT_KEY] = {**profile[pairedstorage.LAYOUT_KEY], "schema": 99}
    assert pairedstorage.active_layout(bad_schema) is None

    # Invalid pair_id is rejected.
    bad_id = dict(profile)
    bad_id[pairedstorage.LAYOUT_KEY] = {**profile[pairedstorage.LAYOUT_KEY], "pair_id": "not-hex"}
    assert pairedstorage.active_layout(bad_id) is None

    # Relative path or NUL byte is rejected.
    bad_rel = dict(profile)
    bad_halves = dict(profile[pairedstorage.LAYOUT_KEY]["halves"])
    bad_halves["install"] = {**bad_halves["install"], "path": "relative/install"}
    bad_rel[pairedstorage.LAYOUT_KEY] = {**profile[pairedstorage.LAYOUT_KEY], "halves": bad_halves}
    assert pairedstorage.active_layout(bad_rel) is None


def test_half_proof_stamping_detects_replacement_and_symlink(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    assert "pair" in folderproof.ROLES
    _cfg, profile, _ih, install_dir, _ph, prefix_dir = _make_paired_profile(tmp_path)
    stamped = pairedstorage.stamp_present_halves(profile)
    assert stamped is True
    layout = pairedstorage.active_layout(profile)
    assert layout is not None
    assert pairedstorage.verify_half_proof(layout.install) is True
    assert pairedstorage.verify_half_proof(layout.prefix) is True

    # Externally replace install_dir (even at the same path): proof must fail.
    other = tmp_path / "replacement"
    other.mkdir()
    install_dir.rename(tmp_path / "old_install")
    other.rename(install_dir)
    assert pairedstorage.verify_half_proof(layout.install) is False

    # Replace prefix_dir with a symlink to a real dir, then re-parse layout (#2517 A-5).
    prefix_target = tmp_path / "symlink_target"
    prefix_target.mkdir()
    prefix_dir.rename(tmp_path / "old_prefix")
    os.symlink(prefix_target, prefix_dir)
    reparsed = pairedstorage.active_layout(profile)
    assert reparsed is not None
    assert reparsed.prefix.path.is_symlink() is True
    assert pairedstorage.verify_half_proof(reparsed.prefix) is False

    # An unstamped half replaced by a symlink must NEVER have a marker written into its target.
    _cfg2, profile2, _ih2, install_dir2, _ph2, _prefix_dir2 = _make_paired_profile(
        tmp_path / "unstamped"
    )
    target2 = tmp_path / "unstamped_target"
    target2.mkdir()
    install_dir2.rename(tmp_path / "unstamped_old")
    os.symlink(target2, install_dir2)
    pairedstorage.stamp_present_halves(profile2)
    assert not (target2 / folderproof.marker_name("pair")).exists()
    assert "proof" not in profile2[pairedstorage.LAYOUT_KEY]["halves"]["install"]


def test_proven_owned_rejects_planted_symlink_at_recorded_path(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    _cfg, profile, _ih, install_dir, _ph, _prefix_dir = _make_paired_profile(tmp_path)
    assert pairedstorage.parse_layout(profile).install.owned is True

    # Plant a symlink at the previously recorded owned path pointing to a foreign directory.
    foreign = tmp_path / "foreign_docs"
    foreign.mkdir()
    install_dir.rename(tmp_path / "moved_aside")
    os.symlink(foreign, install_dir)
    reparsed = pairedstorage.parse_layout(profile)
    assert reparsed is not None
    assert reparsed.install.owned is False

    # Even a path recorded after the link appeared cannot confer ownership through it (#2517).
    profile["owned_paths"]["install_dir"] = str(install_dir.resolve())
    assert not pairedstorage.parse_layout(profile).install.owned


@pytest.mark.parametrize("redirect_parent", [False, True])
def test_redirected_wrapper_cannot_claim_or_stamp_foreign_tree(
    tmp_path, monkeypatch, redirect_parent
):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    _, profile, home, install, *_ = _make_paired_profile(tmp_path)
    replaced = home.parent if redirect_parent else home
    replaced.rename(tmp_path / "old")
    foreign = tmp_path / "foreign"
    target = foreign / install.relative_to(replaced)
    target.mkdir(parents=True)
    replaced.symlink_to(foreign, target_is_directory=True)

    layout = pairedstorage.active_layout(profile)
    assert layout is not None
    assert layout.install.folder == home
    assert not layout.install.owned
    pairedstorage.stamp_present_halves(profile)
    assert not (target / folderproof.marker_name("pair")).exists()
    assert "proof" not in profile[pairedstorage.LAYOUT_KEY]["halves"]["install"]


def test_remountable_pair_proof_survives_st_dev_change_only_for_pair(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    folder = tmp_path / "ntfs_game"
    folder.mkdir()
    proof = folderproof.stamp(folder, "pair")
    record = proof.record()

    real_fstat = os.fstat

    def fake_fstat(fd: int):
        st = real_fstat(fd)
        return os.stat_result(
            (
                st.st_mode,
                st.st_ino,
                st.st_dev + 9999,
                st.st_nlink,
                st.st_uid,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    monkeypatch.setattr(folderproof.os, "fstat", fake_fstat)
    # Strict matches() still rejects a different st_dev.
    assert folderproof.matches(folder, "pair", record) is False
    # Remountable pair match accepts same st_ino + constant-time token across st_dev change.
    assert folderproof.matches_remountable(folder, "pair", record) is True
    half = pairedstorage.Half(
        role="install", key="install_dir", path=folder, folder=None, owned=False, proof=record
    )
    assert pairedstorage.verify_half_proof(half) is True

    # Wrong inode or wrong token must still fail.
    bad_ino = {"id": [proof.dev, proof.ino + 1], "token": proof.token}
    assert folderproof.matches_remountable(folder, "pair", bad_ino) is False
    bad_tok = {"id": [proof.dev, proof.ino], "token": "0" * 32}
    assert folderproof.matches_remountable(folder, "pair", bad_tok) is False

    # Symlink must fail even when target carries the marker.
    link = tmp_path / "link_to_ntfs"
    os.symlink(folder, link)
    assert folderproof.matches_remountable(link, "pair", record) is False

    # Non-pair roles must NEVER use matches_remountable.
    for role in ("moved", "original", "move", "import", "rebuild"):
        with pytest.raises(ValueError):
            folderproof.matches_remountable(folder, role, record)


def test_is_game_files_only_drive_rejects_noexec(tmp_path, monkeypatch):
    from nadare.core import execmount, fstype, pairedstorage, prefixguard

    drive = tmp_path / "ntfs_noexec"
    drive.mkdir()
    monkeypatch.setattr(fstype, "fs_type", lambda _p: "fuseblk")
    monkeypatch.setattr(fstype, "write_problem", lambda _p: None)
    monkeypatch.setattr(prefixguard, "destination_problem", lambda _p, **_k: "cannot create c:")
    monkeypatch.setattr(execmount, "noexec_mount", lambda _p: drive)
    assert pairedstorage.is_game_files_only_drive(drive) is False


def test_single_owned_half_downgrade_does_not_overwrite_schema2_manifest(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    ntfs_install = tmp_path / "ntfs" / "ExistingGame"
    ntfs_install.mkdir(parents=True)
    linux_lib = tmp_path / "linux_lib"
    prefix_home = linux_lib / "Nadare" / "Silver Palace"
    prefix_dir = prefix_home / "prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)

    layout = pairedstorage.build_layout(
        install_path=ntfs_install,
        install_folder=None,
        install_owned=False,
        prefix_path=prefix_dir,
        prefix_folder=prefix_home,
        prefix_owned=True,
    )
    owned_dirs = pairedstorage.legacy_owned_dirs(None, False, prefix_home, True)
    profile: dict = {
        "backend": "direct-silverpalace",
        "title": "Silver Palace",
        "install_dir": str(ntfs_install),
        "prefix": str(prefix_dir),
        "owned_trees": ["prefix"],
        "owned_paths": {"prefix": str(prefix_dir.resolve())},
        pairedstorage.LAYOUT_KEY: layout,
    }
    if owned_dirs:
        profile["owned_dirs"] = owned_dirs
    location.refresh_record(profile, "silverpalace")

    # Older Nadare (4fece400) reads RECORD_KEY -> from has strictly the 4 legacy keys so
    # 4fece400's record_is_current() is True and _recorded_folder() -> (True, None), AND
    # pre-RECORD_KEY older builds call _legacy_game_folder() -> None because owned_dirs is omitted.
    assert set(profile[location.RECORD_KEY]["from"]) == {
        "install_dir",
        "prefix",
        "owned_trees",
        "owned_dirs",
    }
    assert location.record_is_current(profile) is True
    assert location._recorded_folder(profile) == (True, None)
    assert location._legacy_game_folder(profile, "silverpalace") is None
    assert location.game_folders(profile, "silverpalace") == (prefix_home,)


def test_eligibility_and_whole_on_linux_reasons():
    from nadare.core import pairedstorage

    assert pairedstorage.is_split_eligible("direct-silverpalace") is True
    assert pairedstorage.is_split_eligible("direct-bd2") is True
    assert pairedstorage.is_split_eligible("direct-genshin") is True
    for ineligible in (
        "launcher-nikke",
        "stove-czn",
        "native-osu",
        "steam",
        "wine",
        "script",
        "arknights-yostar",
    ):
        assert pairedstorage.is_split_eligible(ineligible) is False

    nikke_reason = pairedstorage.whole_on_linux_reason("launcher-nikke")
    czn_reason = pairedstorage.whole_on_linux_reason("stove-czn")
    assert "Wine prefix" in nikke_reason and "Linux" in nikke_reason
    assert "Wine prefix" in czn_reason and "Linux" in czn_reason
    assert pairedstorage.whole_on_linux_reason("direct-bd2") == ""


def test_location_gamefolders_and_downgrade_safety(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg, profile, install_home, install_dir, prefix_home, prefix_dir = _make_paired_profile(
        tmp_path, prefix_in_default=False
    )
    libraries.add_library(cfg, tmp_path / "linux_lib")
    libraries.add_library(cfg, tmp_path / "ntfs", allow_game_files_only=True)

    # Single-folder answer is None so legacy single-home operations do not misapply.
    assert location.game_folder(profile, "silverpalace") is None
    assert set(location.game_folders(profile, "silverpalace")) == {
        install_home.resolve(),
        prefix_home.resolve(),
    }

    # Both halves' wrapper folders and tree paths are claimed against overlap.
    assert location.overlapping(cfg.profiles, install_home / "other", excluding="other") is not None
    assert location.overlapping(cfg.profiles, prefix_home / "other", excluding="other") is not None
    assert location.overlapping(cfg.profiles, install_dir, excluding="other") is not None
    assert location.overlapping(cfg.profiles, prefix_dir, excluding="other") is not None

    # Placement reports both locations with no stray paths.
    place = gamefolders.placement(cfg, "silverpalace")
    assert place is not None
    assert place.stray == {}
    assert place.folder == install_home.resolve()
    assert place.library == (tmp_path / "ntfs").resolve()
    paired = gamefolders.paired_placement(cfg, "silverpalace")
    assert paired is not None
    assert paired.install_folder == install_home.resolve()
    assert paired.prefix_folder == prefix_home.resolve()
    assert paired.install_library == (tmp_path / "ntfs").resolve()
    assert paired.prefix_library == (tmp_path / "linux_lib").resolve()
    assert gamefolders.reset_stray(cfg, "silverpalace") == []

    # Location record is paired and keeps folder=None for older builds.
    record = location.build_record(profile, "silverpalace")
    assert record is not None
    assert record["folder"] is None
    assert record["mode"] == "paired"

    # Simulate an older Nadare build (no knowledge of storage_layout):
    # - _legacy_game_folder sees 2 owned_dirs -> returns None (never guesses one half).
    # - relink.managed_home returns None (never moves one half thinking it's whole).
    # - importmove.movable returns False (never treats it as an import).
    assert location._legacy_game_folder(profile, "silverpalace") is None
    assert relink.managed_home(profile) is None
    assert importmove.movable(cfg, "silverpalace") is False


def test_damaged_proof_cannot_be_restamped_as_a_fresh_install(tmp_path, monkeypatch):
    from nadare.core import pairedstorage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    _, profile, _, install, *_ = _make_paired_profile(tmp_path)
    assert pairedstorage.stamp_present_halves(profile)
    entry = profile[pairedstorage.LAYOUT_KEY]["halves"]["install"]
    entry["proof"]["id"] = []
    install.rename(tmp_path / "original")
    install.mkdir()
    assert not pairedstorage.stamp_present_halves(profile)
    assert not (install / folderproof.marker_name("pair")).exists()
