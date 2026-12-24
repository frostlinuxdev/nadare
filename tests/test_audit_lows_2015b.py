# SPDX-License-Identifier: GPL-3.0-or-later
"""#2015 audit lows: installed files are synced before they replace the old ones (P03 F4), the
support report's game-folder walk is bounded (P12 F2), and a config save keeps the last copy
that still listed games (P09 F3)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from nadare.core import atomicfile, kuropatch, report, sevenz
from nadare.core import config as config_mod
from nadare.core.config import Config

sys.path.insert(0, str(Path(__file__).parent))
from test_1252_kuropatch import NEW_A, game  # noqa: E402,F401  (fixture reused)

FIX = Path(__file__).parent / "fixtures" / "sevenz"


def _record(monkeypatch, module):
    """Record fsync and replace calls made through ``module.os`` in order."""
    events: list[tuple[str, str]] = []
    real_fsync, real_replace = os.fsync, os.replace
    fds: dict[int, str] = {}

    def fsync(fd):
        try:
            fds[fd] = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            fds[fd] = "?"
        events.append(("fsync", fds[fd]))
        return real_fsync(fd)

    def replace(src, dst, *a, **k):
        events.append(("replace", os.fspath(src)))
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(module.os, "fsync", fsync)
    monkeypatch.setattr(module.os, "replace", replace)
    return events


def _synced_before_replace(events) -> list[str]:
    """Sources replaced without an fsync of that same path first."""
    synced: set[str] = set()
    missing = []
    for kind, path in events:
        if kind == "fsync":
            synced.add(path)
        elif path not in synced:
            missing.append(path)
    return missing


# ---- P03 F4: fsync before os.replace ------------------------------------------------------
def test_a_7z_member_is_synced_before_it_replaces_the_installed_file(tmp_path, monkeypatch):
    dest = tmp_path / "install"
    dest.mkdir()
    # Without the shared flush of many members (test_7z_syncs_2806.py), so each one shows here.
    monkeypatch.setattr(atomicfile, "sync_filesystem", lambda folder: False)
    events = _record(monkeypatch, sevenz)
    with open(FIX / "lzma2.7z", "rb") as fh:
        sevenz.extract(fh, dest)
    replaced = [p for k, p in events if k == "replace"]
    assert replaced, "the fixture extracts files"
    assert _synced_before_replace(events) == []


def test_a_krdiff_output_is_synced_before_it_replaces_the_game_file(game, monkeypatch):  # noqa: F811
    root, plan, fetch, _, _ = game
    events = _record(monkeypatch, kuropatch)
    outcome = kuropatch.apply(kuropatch.prepare(plan, "3.7.2", fetch), plan, root)
    assert outcome.applied == 1
    assert (root / "Client" / "a.pak").read_bytes() == NEW_A
    assert [p for k, p in events if k == "replace"]
    assert _synced_before_replace(events) == []


# ---- P12 F2: bounded walk of the game folder ----------------------------------------------
def test_the_report_walk_of_the_game_folder_stops_at_its_budget(tmp_path, monkeypatch):
    game_dir = tmp_path / "game"
    for i in range(30):
        (game_dir / f"d{i:02d}").mkdir(parents=True)
        (game_dir / f"d{i:02d}" / "f.bin").write_bytes(b"x")
    (game_dir / "d29" / "anticheat.sys").write_bytes(b"x")
    monkeypatch.setattr(report, "GAME_FOLDER_WALK_LIMIT", 10)
    notes = report._game_folder_notes(game_dir)
    assert any("stopped after 10 entries" in n for n in notes)


def test_the_report_walk_finds_files_within_its_budget(tmp_path):
    game_dir = tmp_path / "game"
    (game_dir / "bin").mkdir(parents=True)
    (game_dir / "bin" / "ucldr_x.dll").write_bytes(b"x")
    (game_dir / "crashpad").mkdir()
    notes = report._game_folder_notes(game_dir)
    assert "Game file: ucldr_x.dll size=1" in notes
    assert "Game dump folder: crashpad" in notes
    assert not any("stopped after" in n for n in notes)


def test_the_report_walk_budget_is_sane():
    assert 10_000 <= report.GAME_FOLDER_WALK_LIMIT <= 200_000


# ---- P09 F3: the last config with games is kept ------------------------------------------
def _write(path: Path, profiles: dict) -> None:
    path.write_text(json.dumps({"profiles": profiles}))


def test_a_save_keeps_the_previous_config_beside_it(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.profiles["one"] = {"backend": "wine"}
    cfg.save()
    cfg.profiles["two"] = {"backend": "wine"}
    cfg.save()
    backup = path.with_name(path.name + config_mod.BACKUP_SUFFIX)
    kept = json.loads(backup.read_text())
    assert set(kept["profiles"]) == {"one"}
    assert oct(backup.stat().st_mode & 0o777) == oct(0o600)


def test_an_empty_library_never_replaces_the_backup(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.profiles["one"] = {"backend": "wine"}
    cfg.save()
    cfg.profiles["two"] = {"backend": "wine"}
    cfg.save()  # backup: {one}
    # Another writer empties the library; Nadare loads it and saves twice.
    _write(path, {})
    cfg = Config.load(path)
    cfg.save()
    cfg.save()
    backup = path.with_name(path.name + config_mod.BACKUP_SUFFIX)
    # The {one, two} file was overwritten outside Nadare; the last copy Nadare replaced
    # that still listed games is the one kept.
    assert set(json.loads(backup.read_text())["profiles"]) == {"one"}


def test_a_failed_backup_never_fails_the_save(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.profiles["one"] = {"backend": "wine"}
    cfg.save()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(config_mod.atomicfile, "write", boom)
    cfg.profiles["two"] = {"backend": "wine"}
    cfg.save()
    assert set(json.loads(path.read_text())["profiles"]) == {"one", "two"}


@pytest.mark.parametrize("profiles", [{}, None])
def test_no_backup_from_a_config_without_games(tmp_path, profiles):
    path = tmp_path / "config.json"
    if profiles is not None:
        _write(path, profiles)
    cfg = Config.load(path)
    cfg.save()
    cfg.save()
    assert not path.with_name(path.name + config_mod.BACKUP_SUFFIX).exists()
