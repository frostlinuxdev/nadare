# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2517 step 3: schema-2 manifests, scan/reunite, adoption, reuse, repairs, spares."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from nadare.core import gamefinder, libraries, pairedstorage, paths
from nadare.core.config import Config
from nadare.gui.libraries_panel import LibrariesPanel


def _setup_paired_game(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str = "silverpalace",
    kind: str = "direct-silverpalace",
    title: str = "Silver Palace",
    prefix_in_default: bool = True,
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    ntfs_root = tmp_path / "ntfs"
    install_home = ntfs_root / "Nadare" / title
    install_dir = install_home / "install"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"game")

    if prefix_in_default:
        prefix_root = paths.profiles_dir()
        prefix_home = prefix_root / name
    else:
        prefix_root = tmp_path / "linux_lib"
        prefix_home = prefix_root / "Nadare" / title
    prefix_dir = prefix_home / "prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)
    (prefix_dir / "system.reg").write_text("reg\n", encoding="utf-8")

    cfg = Config.load(tmp_path / "config.json")
    maker = libraries.install_id(cfg)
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
    cfg.add_profile(
        name,
        backend=kind,
        title=title,
        install_dir=str(install_dir),
        prefix=str(prefix_dir),
        owned_trees=["install_dir", "prefix"],
        owned_paths={
            "install_dir": str(install_dir.resolve()),
            "prefix": str(prefix_dir.resolve()),
        },
        owned_dirs=[str(install_home), str(prefix_home)],
        **{pairedstorage.LAYOUT_KEY: layout},
    )
    return (
        cfg,
        maker,
        pair_id,
        ntfs_root,
        install_home,
        install_dir,
        prefix_root,
        prefix_home,
        prefix_dir,
    )


def test_paired_manifests_write_only_relative_own_role_never_external_paths(tmp_path, monkeypatch):
    (
        cfg,
        maker,
        pair_id,
        _ntfs_root,
        install_home,
        install_dir,
        _prefix_root,
        prefix_home,
        prefix_dir,
    ) = _setup_paired_game(tmp_path, monkeypatch)

    written = libraries.record_new_game(cfg.profiles["silverpalace"], "silverpalace", maker=maker)
    assert written is not None

    inst_file = install_home / libraries.MANIFEST_NAME
    pref_file = prefix_home / libraries.MANIFEST_NAME
    assert inst_file.is_file()
    assert pref_file.is_file()

    inst_raw = json.loads(inst_file.read_text(encoding="utf-8"))
    pref_raw = json.loads(pref_file.read_text(encoding="utf-8"))
    assert inst_raw["schema"] == 2
    assert inst_raw["role"] == "install"
    assert inst_raw["pair_id"] == pair_id
    assert inst_raw["install"] == "install"
    assert "prefix" not in inst_raw
    assert str(prefix_home) not in json.dumps(inst_raw)

    assert pref_raw["schema"] == 2
    assert pref_raw["role"] == "prefix"
    assert pref_raw["pair_id"] == pair_id
    assert pref_raw["prefix"] == "prefix"
    assert "install" not in pref_raw
    assert str(install_home) not in json.dumps(pref_raw)

    m_inst = libraries.read_manifest(install_home)
    m_pref = libraries.read_manifest(prefix_home)
    assert m_inst is not None
    assert m_inst.role == "install"
    assert m_inst.pair_id == pair_id
    assert m_inst.install_dir == install_dir.resolve()
    assert m_inst.prefix is None

    assert m_pref is not None
    assert m_pref.role == "prefix"
    assert m_pref.pair_id == pair_id
    assert m_pref.prefix == prefix_dir.resolve()
    assert m_pref.install_dir is None


@pytest.mark.parametrize(
    ("field", "reason"), [("pair_id", "replaced_folder"), ("role", "swapped_folder")]
)
def test_backfill_preserves_conflicting_manifest_before_first_stamp(
    tmp_path, monkeypatch, field, reason
):
    from nadare.core import storage

    cfg, maker, _, _, home, *_ = _setup_paired_game(tmp_path, monkeypatch)
    profile = cfg.profiles["silverpalace"]
    libraries.record_new_game(profile, "silverpalace", maker=maker)
    # Another drive with a game made by this same Nadare appeared at the mount point (#2517).
    manifest = home / libraries.MANIFEST_NAME
    other = json.loads(manifest.read_text(encoding="utf-8"))
    if field == "pair_id":
        other[field] = pairedstorage.new_pair_id()
    else:
        other[field] = "prefix"  # A damaged manifest still carries the opposite role.
    manifest.write_text(json.dumps(other), encoding="utf-8")
    before = manifest.read_bytes()
    assert storage.check_profile_storage(profile, for_removal=True).reason == reason
    for _ in range(2):
        libraries.backfill(cfg)
        problem = storage.check_profile_storage(profile, for_removal=True)
        assert problem is not None and problem.reason == reason
        assert manifest.read_bytes() == before


def test_schema2_manifest_rejects_external_or_wrong_role_paths(tmp_path):
    game_dir = tmp_path / "Nadare" / "Silver Palace"
    (game_dir / "install").mkdir(parents=True)
    (game_dir / "prefix").mkdir(parents=True)
    pid = pairedstorage.new_pair_id()

    # An install-role manifest naming a prefix path (even a relative one!) must be rejected.
    for bad_prefix in (str(tmp_path / "evil"), "prefix"):
        (game_dir / libraries.MANIFEST_NAME).write_text(
            json.dumps(
                {
                    "schema": 2,
                    "backend": "direct-silverpalace",
                    "title": "Silver Palace",
                    "role": "install",
                    "pair_id": pid,
                    "install": "install",
                    "prefix": bad_prefix,
                    "made_by_nadare": ["install"],
                }
            ),
            encoding="utf-8",
        )
        assert libraries.read_manifest(game_dir) is None

    # Extra external pointer fields in an otherwise valid schema-2 manifest are never followed.
    (game_dir / libraries.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": 2,
                "backend": "direct-silverpalace",
                "title": "Silver Palace",
                "role": "install",
                "pair_id": pid,
                "install": "install",
                "partner_path": str(tmp_path / "evil_partner"),
                "made_by_nadare": ["install"],
            }
        ),
        encoding="utf-8",
    )
    manifest = libraries.read_manifest(game_dir)
    assert manifest is not None
    assert manifest.partner_dir is None
    assert manifest.prefix is None


def test_lost_config_reunion_requires_confirmation_and_keeps_halves_unowned(tmp_path, monkeypatch):
    (
        cfg,
        maker,
        pair_id,
        ntfs_root,
        install_home,
        install_dir,
        prefix_root,
        prefix_home,
        prefix_dir,
    ) = _setup_paired_game(tmp_path, monkeypatch, prefix_in_default=False)
    libraries.record_new_game(cfg.profiles["silverpalace"], "silverpalace", maker=maker)

    # Simulate a lost config: brand new config with a different install_id.
    fresh = Config.load(tmp_path / "fresh_config.json")
    libraries.install_id(fresh)
    found_ntfs, _ = libraries.scan(fresh, ntfs_root)
    found_linux, _ = libraries.scan(fresh, prefix_root)
    reunited, notes = libraries.reunite_pairs(found_ntfs + found_linux)

    assert len(reunited) == 1
    pair = reunited[0]
    assert pair.pair_id == pair_id
    assert pair.install_dir == install_dir.resolve()
    assert pair.prefix == prefix_dir.resolve()
    assert pair.partner_dir == prefix_home.resolve()
    assert pair.needs_confirmation is True

    # Adopting after lost config creates a paired profile with both halves UNOWNED.
    adopted_name = libraries.adopt(fresh, pair)
    adopted = fresh.profiles[adopted_name]
    layout = pairedstorage.active_layout(adopted)
    assert layout is not None
    assert layout.pair_id == pair_id
    assert layout.install.owned is False
    assert layout.prefix.owned is False
    assert "owned_trees" not in adopted
    assert "owned_dirs" not in adopted

    # Even with the SAME install_id, reuniting two halves STILL requires confirmation (Decision 3),
    # and once confirmed, preserves ownership for matching maker.
    same_cfg = Config.load(tmp_path / "same_maker.json")
    same_cfg.data["install_id"] = maker
    f1, _ = libraries.scan(same_cfg, ntfs_root)
    f2, _ = libraries.scan(same_cfg, prefix_root)
    reunited_same, _ = libraries.reunite_pairs(f1 + f2)
    assert len(reunited_same) == 1
    assert reunited_same[0].needs_confirmation is True
    adopted_same = libraries.adopt(same_cfg, reunited_same[0])
    layout_same = pairedstorage.active_layout(same_cfg.profiles[adopted_same])
    assert layout_same is not None
    assert layout_same.install.owned is True
    assert layout_same.prefix.owned is True

    # A local prefix paired with foreign game files keeps only per-tree ownership
    # so older builds cannot claim a single wrapper when they scan libraries (#2517).
    mixed = Config.load(tmp_path / "mixed.json")
    mixed.data["install_id"] = maker
    mixed_name = libraries.adopt(mixed, replace(pair, install_id=None))
    mixed_profile = mixed.profiles[mixed_name]
    assert mixed_profile["owned_trees"] == ["prefix"]
    assert "owned_dirs" not in mixed_profile


def test_missing_half_duplicate_titles_and_stale_duplicate_pair_ids(tmp_path, monkeypatch):
    (
        cfg,
        maker,
        pair_id,
        ntfs_root,
        install_home,
        _install_dir,
        prefix_root,
        prefix_home,
        _prefix_dir,
    ) = _setup_paired_game(tmp_path, monkeypatch, prefix_in_default=False)
    libraries.record_new_game(cfg.profiles["silverpalace"], "silverpalace", maker=maker)

    fresh = Config.load(tmp_path / "fresh.json")
    # 1. Missing prefix half (only NTFS drive scanned): must prompt to reconnect, never fabricate.
    only_install, _ = libraries.scan(fresh, ntfs_root)
    reunited_missing, notes_missing = libraries.reunite_pairs(only_install)
    assert reunited_missing == []
    assert any("missing" in n.lower() and "prefix" in n.lower() for n in notes_missing)

    # 2. Missing install half (only Linux drive scanned): lone prefix is not adopted.
    only_prefix, _ = libraries.scan(fresh, prefix_root)
    reunited_p, notes_p = libraries.reunite_pairs(only_prefix)
    assert reunited_p == []
    assert any("missing" in n.lower() for n in notes_p)

    # 3. Duplicate title with DIFFERENT pair_ids: never paired together!
    other_linux = tmp_path / "other_linux"
    other_prefix_home = other_linux / "Nadare" / "Silver Palace"
    (other_prefix_home / "prefix" / "drive_c").mkdir(parents=True)
    (other_prefix_home / libraries.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": 2,
                "backend": "direct-silverpalace",
                "title": "Silver Palace",
                "role": "prefix",
                "pair_id": pairedstorage.new_pair_id(),  # different ID
                "prefix": "prefix",
                "made_by_nadare": ["prefix"],
            }
        ),
        encoding="utf-8",
    )
    other_found, _ = libraries.scan(fresh, other_linux)
    reunited_diff, notes_diff = libraries.reunite_pairs(only_install + other_found)
    assert reunited_diff == []
    assert notes_diff

    # 4. Duplicate/stale SAME pair_id (two install halves with same pair_id): ambiguous, refuse!
    dup_ntfs = tmp_path / "dup_ntfs"
    dup_home = dup_ntfs / "Nadare" / "Silver Palace Copy"
    (dup_home / "install").mkdir(parents=True)
    (dup_home / libraries.MANIFEST_NAME).write_text(
        (install_home / libraries.MANIFEST_NAME).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    dup_found, _ = libraries.scan(fresh, dup_ntfs)
    reunited_dup, notes_dup = libraries.reunite_pairs(only_install + dup_found + only_prefix)
    assert reunited_dup == []
    assert any("duplicate" in n.lower() or "ambiguous" in n.lower() for n in notes_dup)


def test_reusable_folder_repairs_and_spares_protect_paired_halves(tmp_path, monkeypatch):
    (
        cfg,
        maker,
        _pair_id,
        ntfs_root,
        install_home,
        install_dir,
        prefix_root,
        prefix_home,
        prefix_dir,
    ) = _setup_paired_game(tmp_path, monkeypatch, prefix_in_default=False)
    libraries.record_new_game(cfg.profiles["silverpalace"], "silverpalace", maker=maker)
    libraries.add_library(cfg, prefix_root)
    libraries.add_library(cfg, ntfs_root, allow_game_files_only=True)

    spec = libraries.GameSpec(
        kind="direct-silverpalace", title="Silver Palace", exes=("SilverPalaceClient.exe",)
    )

    # While active profile claims install_home, reusable_folder refuses it.
    assert libraries.reusable_folder(cfg, install_home, spec) is None

    # Active paired halves must NEVER be offered or deleted as spares.
    fake_chosen = gamefinder.Copy(
        game_dir=tmp_path / "other_chosen",
        library=None,
        install_dir=tmp_path / "other_chosen" / "install",
        prefix=tmp_path / "other_chosen" / "prefix",
        made_by_nadare=(),
        version=None,
        complete=True,
        recorded=False,
        from_manifest=False,
        kind="direct-silverpalace",
    )
    spare_install = gamefinder.Spare(install_home, "install_dir", install_dir, 10)
    spare_prefix = gamefinder.Spare(prefix_home, "prefix", prefix_dir, 10)
    assert gamefinder.remove_spare(cfg, "silverpalace", spare_install, fake_chosen) != ""
    assert gamefinder.remove_spare(cfg, "silverpalace", spare_prefix, fake_chosen) != ""
    assert install_dir.is_dir() and prefix_dir.is_dir()

    # Even a non-overlapping folder carrying the active profile's pair_id is refused as a spare.
    same_id_dir = prefix_root / "Nadare" / "Same Pair ID"
    (same_id_dir / "prefix" / "drive_c").mkdir(parents=True)
    (same_id_dir / libraries.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": 2,
                "backend": "direct-silverpalace",
                "title": "Silver Palace",
                "role": "prefix",
                "pair_id": _pair_id,
                "prefix": "prefix",
                "made_by_nadare": ["prefix"],
                "install_id": maker,
            }
        ),
        encoding="utf-8",
    )
    spare_same_id = gamefinder.Spare(same_id_dir, "prefix", same_id_dir / "prefix", 10)
    reason = gamefinder.remove_spare(cfg, "silverpalace", spare_same_id, fake_chosen)
    assert "paired storage" in reason
    assert (same_id_dir / "prefix").is_dir()

    # A lone schema-2 half on disk is never offered as a complete Copy by find_copies.
    stray_dir = prefix_root / "Nadare" / "Stray Half"
    (stray_dir / "prefix" / "drive_c").mkdir(parents=True)
    (stray_dir / libraries.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": 2,
                "backend": "direct-silverpalace",
                "title": "Silver Palace",
                "role": "prefix",
                "pair_id": pairedstorage.new_pair_id(),
                "prefix": "prefix",
                "made_by_nadare": ["prefix"],
            }
        ),
        encoding="utf-8",
    )
    copies = gamefinder.find_copies(cfg, "silverpalace", spec)
    assert all(c.game_dir != stray_dir.resolve() for c in copies)


def test_libraries_panel_reunited_pair_starts_unticked_and_names_both_folders(
    tmp_path, monkeypatch, qtbot
):
    (
        cfg,
        maker,
        _pair_id,
        ntfs_root,
        install_home,
        _install_dir,
        prefix_root,
        prefix_home,
        _prefix_dir,
    ) = _setup_paired_game(tmp_path, monkeypatch, prefix_in_default=False)
    libraries.record_new_game(cfg.profiles["silverpalace"], "silverpalace", maker=maker)

    fresh = Config.load(tmp_path / "fresh_gui.json")
    libraries.add_library(fresh, prefix_root)
    libraries.add_library(fresh, ntfs_root, allow_game_files_only=True)

    seen_items: list[tuple[str, bool]] = []

    def chooser(items):
        seen_items.extend(items)
        return [False] * len(items)

    panel = LibrariesPanel(choose=chooser)
    qtbot.addWidget(panel)
    panel.load(fresh)
    panel.find_games()

    assert len(seen_items) == 1
    label, checked = seen_items[0]
    assert checked is False  # Decision 3: always requires explicit confirmation!
    assert "Silver Palace" in label
    assert libraries.display_path(install_home) in label
    assert libraries.display_path(prefix_home) in label


@pytest.mark.parametrize("writer", ["backfill", "record_new_game"])
def test_replaced_half_gets_no_ownership_manifest(tmp_path, monkeypatch, writer):
    cfg, maker, _, _, home, install, *_ = _setup_paired_game(tmp_path, monkeypatch)
    profile = cfg.profiles["silverpalace"]
    assert pairedstorage.stamp_present_halves(profile)
    home.rename(tmp_path / "original")
    install.mkdir(parents=True)
    (install / "unrelated").write_bytes(b"keep")
    for _ in range(2):
        if writer == "backfill":
            libraries.backfill(cfg)
        else:
            libraries.record_new_game(profile, "silverpalace", maker=maker)
        assert not (home / libraries.MANIFEST_NAME).exists()
