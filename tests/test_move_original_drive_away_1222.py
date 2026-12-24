# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A Move's leftover original is not forgotten while a drive of the move is unplugged.

The window drops the record of an original that is gone. A folder on a drive that is not
plugged in looks the same, so the old copy stayed on that drive for good and nothing named it.
With the copy's drive away, the player was told to delete the original themselves.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from nadare.core import libraries, relocate, storage
from nadare.core.config import Config


@pytest.fixture
def drives(tmp_path, monkeypatch):
    """Two drives; ``away`` holds the ones that are unplugged now."""
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key.lower()))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    away: set[Path] = set()

    def gone(target: Path) -> bool:
        return any(drive == target or drive in Path(target).parents for drive in away)

    monkeypatch.setattr(storage, "_drive_looks_gone", gone)

    class Drives:
        old = tmp_path / "usb"
        new = tmp_path / "ssd"

        @staticmethod
        def unplug(drive: Path) -> None:
            drive.rename(drive.with_name(drive.name + ".away"))
            away.add(drive)

        @staticmethod
        def plug(drive: Path) -> None:
            drive.with_name(drive.name + ".away").rename(drive)
            away.discard(drive)

    return Drives


@pytest.fixture
def moved(drives, tmp_path):
    """A game moved from one drive to the other; its original is still to delete."""
    old, new = drives.old / "bd2", drives.new / "bd2"
    (old / "drive_c").mkdir(parents=True)
    (old / "system.reg").write_text("reg")
    new.parent.mkdir()
    shutil.copytree(old, new, symlinks=True)
    config = Config.load(tmp_path / "config.json")
    changes = relocate.with_pending_original({"prefix": str(new)}, {}, old, new)
    config.add_profile("bd2", backend="direct-bd2", title="BD2", **changes)
    config.save()
    return config, old, new


@pytest.fixture
def cleanup(monkeypatch):
    """Run the window's background clean-up at once and collect what it tells the player."""
    from nadare.gui.settings_parts import move as move_ui

    told: list[Path] = []
    monkeypatch.setattr(move_ui, "_tell_kept", lambda old, _reason: told.append(old))
    monkeypatch.setattr(move_ui.QThreadPool, "start", lambda _pool, job: job.run())

    def run(config: Config) -> list[Path]:
        libraries.backfill(config)
        for name, old, new in relocate.pending_originals(config):
            move_ui.remove_original_quietly(config, name, old, new, recheck=True)
        return told

    return run


def test_the_original_is_deleted_once_its_drive_is_back(qapp, drives, moved, cleanup):
    config, old, new = moved
    drives.unplug(drives.old)
    assert cleanup(config) == []
    drives.plug(drives.old)
    assert cleanup(config) == []
    assert not old.exists() and (new / "system.reg").is_file()
    assert relocate.PENDING_ORIGINALS not in config.profiles["bd2"]


def test_nobody_is_told_to_delete_the_original_while_the_copy_is_away(
    qapp, drives, moved, cleanup
):
    config, old, _new = moved
    drives.unplug(drives.new)
    assert cleanup(config) == []
    assert (old / "system.reg").is_file()
    drives.plug(drives.new)
    assert cleanup(config) == []
    assert not old.exists()


@pytest.mark.parametrize("side", ["old", "new"])
def test_a_drive_that_goes_during_the_clean_up_keeps_the_record(
    qapp, drives, moved, cleanup, monkeypatch, side
):
    config, _old, _new = moved
    before = list(config.profiles["bd2"][relocate.PENDING_ORIGINALS])

    def cut_off(*_args, **_kwargs):
        drives.unplug(getattr(drives, side))
        return relocate.OriginalRemoval(False, "Could not remove it")

    monkeypatch.setattr(relocate, "remove_original", cut_off)
    assert cleanup(config) == []
    assert config.profiles["bd2"][relocate.PENDING_ORIGINALS] == before


def test_an_original_that_is_really_gone_is_forgotten(drives, moved):
    config, old, _new = moved
    shutil.rmtree(old)
    assert relocate.prune_pending_originals(config.profiles["bd2"]) is True
    assert relocate.PENDING_ORIGINALS not in config.profiles["bd2"]


def test_a_copy_that_is_really_gone_is_told_once(qapp, drives, moved, cleanup):
    config, old, new = moved
    shutil.rmtree(new)
    assert cleanup(config) == [old]
    assert cleanup(config) == [old]  # said once, not on every start
    assert (old / "system.reg").is_file()


def test_a_removed_original_is_forgotten_even_if_its_place_looks_unplugged(
    qapp, drives, moved, cleanup, monkeypatch
):
    config, old, _new = moved
    monkeypatch.setattr(storage, "_drive_looks_gone", lambda path: not Path(path).exists())
    assert cleanup(config) == []
    assert not old.exists()
    assert relocate.PENDING_ORIGINALS not in config.profiles["bd2"]


@pytest.mark.parametrize("window", [False, True])
def test_uninstall_names_the_old_copy_it_forgets(drives, moved, window):
    from nadare.core import removal

    config, old, _new = moved
    drives.unplug(drives.old)
    # The window drops the profile itself after the worker is done.
    result = removal.remove_game(config, "bd2", drop_profile=not window, save=not window)
    assert not result.profile_kept
    assert [w for w in result.warnings if str(old) in w]


def test_uninstall_says_nothing_about_a_deleted_original(drives, moved):
    from nadare.core import removal

    config, old, _new = moved
    shutil.rmtree(old)
    result = removal.remove_game(config, "bd2")
    assert not [w for w in result.warnings if str(old) in w]
