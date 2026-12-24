# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Work that is still going on, or stopped half-way, when a whole setup moves or goes away.

* The move to the Flatpak renames Nadare's data folder. Under a running install the rest of the
  download would land in a folder nobody reads, so it waits for every operation lock.
* The full uninstall keeps games unless they are chosen. A Move or a prefix rebuild that a crash
  cut off has the game under a path only its record names; the record is settled first, and
  what cannot be settled is kept.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core import (
    flatpakmove,
    libraries,
    paths,
    prefixmove,
    process,
    relocate,
    runlock,
    uninstall_all,
)
from nadare.core.config import Config
from tests.test_1353_move_to_flatpak import FakeFlatpak


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    for fn in (paths.data_dir, paths.config_dir, paths.state_dir, paths.cache_dir):
        assert str(fn()).startswith(str(tmp_path))  # never the real home
        fn().mkdir(parents=True, exist_ok=True)
    return Config.load(paths.config_file())


def _game(cfg, name="pgr", backend="direct-pgr", key="install_dir", rel="game") -> Path:
    folder = paths.profiles_dir() / name / rel
    folder.mkdir(parents=True)
    (folder / "game.exe").write_text("MZ")
    cfg.add_profile(name, backend=backend, title=name.upper(), owned_trees=[key],
                    **{key: str(folder)})
    cfg.save()
    return folder


def _uninstall(cfg, tmp_path, **kwargs):
    return uninstall_all.run(
        cfg, applications_dir=tmp_path / "apps", desktop_dir=tmp_path / "desk", **kwargs
    )


# ---- the move to the Flatpak ---------------------------------------------------------------
def test_the_flatpak_move_waits_for_a_running_install(cfg, tmp_path):
    folder = _game(cfg)
    with process.OperationLock("pgr"):
        why = flatpakmove.refusal(cfg, home=tmp_path, run=FakeFlatpak())
        assert why and "installing, updating" in why
        with pytest.raises(flatpakmove.MoveRefused):
            flatpakmove.move(cfg, home=tmp_path, run=FakeFlatpak())
        assert (folder / "game.exe").exists()
    assert flatpakmove.refusal(cfg, home=tmp_path, run=FakeFlatpak()) is None


def test_the_flatpak_move_waits_for_a_game_that_is_starting(cfg, tmp_path):
    _game(cfg)
    with runlock.one_play("pgr"):
        assert flatpakmove.refusal(cfg, home=tmp_path, run=FakeFlatpak())


# ---- the full uninstall --------------------------------------------------------------------
def _cut_off_move(cfg, src: Path, dst: Path, *, known: bool) -> None:
    """The state a Move leaves when it is killed right after its rename."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    relocate.begin_move(cfg.profiles["pgr"], src, dst)
    if not known:  # a record of an old version, which proves nothing
        cfg.profiles["pgr"][relocate.MOVE_IN_PROGRESS] = {"from": str(src), "to": str(dst)}
    cfg.save()
    os.rename(src, dst)


@pytest.mark.parametrize("known", [True, False])
def test_uninstall_keeps_a_game_whose_move_was_cut_off(cfg, tmp_path, known):
    src = _game(cfg)
    dst = paths.data_dir() / "library2" / "PGR"
    _cut_off_move(cfg, src, dst, known=known)
    libraries.settle_interrupted(cfg)
    assert (cfg.profiles["pgr"].get("install_dir") == str(dst)) is known
    assert (relocate.MOVE_IN_PROGRESS in cfg.profiles["pgr"]) is not known
    _uninstall(cfg, tmp_path)
    assert (dst / "game.exe").exists()


def test_uninstall_never_settles_a_move_that_still_runs(cfg, tmp_path):
    src = _game(cfg)
    dst = paths.data_dir() / "library2" / "PGR"
    _cut_off_move(cfg, src, dst, known=True)
    record = dict(cfg.profiles["pgr"][relocate.MOVE_IN_PROGRESS])
    with process.OperationLock("pgr"):
        report = _uninstall(cfg, tmp_path)
    assert report.refused and "pgr" in cfg.profiles
    assert cfg.profiles["pgr"][relocate.MOVE_IN_PROGRESS] == record
    assert (dst / "game.exe").exists()


@pytest.mark.parametrize("new_prefix", [True, False])
def test_uninstall_with_backups_keeps_the_game_of_a_cut_off_rebuild(cfg, tmp_path, new_prefix):
    prefix = _game(cfg, "nikke", "launcher-nikke", "prefix", "prefix/drive_c/NIKKE").parents[1]
    cfg.profiles["nikke"]["prefix"] = str(prefix)
    ctx = SimpleNamespace(profile=cfg.profiles["nikke"], config=cfg)
    prefixmove.begin_rebuild(ctx, prefix, [])
    if new_prefix:
        (prefix / "drive_c").mkdir(parents=True)
    _uninstall(cfg, tmp_path, backups=True)
    assert list(paths.profiles_dir().glob("nikke/prefix*/drive_c/NIKKE/game.exe"))


def test_the_backup_of_an_unsettled_rebuild_is_never_offered(cfg, tmp_path):
    prefix = _game(cfg, "nikke", "launcher-nikke", "prefix", "prefix/drive_c/NIKKE").parents[1]
    cfg.profiles["nikke"]["prefix"] = str(prefix)
    ctx = SimpleNamespace(profile=cfg.profiles["nikke"], config=cfg)
    backup = prefixmove.begin_rebuild(ctx, prefix, [])
    cfg.profiles["nikke"][prefixmove.REBUILD_KEY]["token"] = "0" * 32  # cannot be proven
    cfg.save()
    groups = {group.key: group for group in uninstall_all.plan(cfg)}
    assert backup not in groups["backups"].paths
    _uninstall(cfg, tmp_path, backups=True)
    assert (backup / "drive_c" / "NIKKE" / "game.exe").exists()
