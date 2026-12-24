# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
# ruff: noqa: F811 - tests take the fixtures imported below as arguments
"""A second Uninstall keeps what the first, cut-off one recorded (#2811).

The record of a cut-off Uninstall says which folders Nadare already deleted. Every new attempt
wrote it afresh from the folders that still exist, so after two failed attempts the game could
not be uninstalled any more; and an attempt that was refused dropped the record altogether.
"""

from __future__ import annotations

import json

import pytest
from _gui_smoke_helpers import (  # noqa: F401 - helpers and pytest fixtures, found by name
    _collect_garbage_between_tests,
    _empty_config,
    _wait_for,
    qapp,
)

from nadare.core import removal
from nadare.gui.main_window import MainWindow

BOTH = ["install_dir", "prefix", "wineprefix"]


@pytest.fixture
def game(tmp_path, monkeypatch):
    """A game whose first Uninstall deleted the game folder and stopped before the prefix."""
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key.lower()))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    install, prefix = tmp_path / "games/g/install", tmp_path / "games/g/prefix"
    (prefix / "drive_c").mkdir(parents=True)
    cfg = _empty_config(tmp_path)
    cfg.add_profile(
        "g",
        backend="wine",
        title="G",
        install_dir=str(install),
        prefix=str(prefix),
        owned_trees=["install_dir", "prefix"],
        installed_paths={"install_dir": str(install), "prefix": str(prefix)},
        removal_pending={"install_dir": str(install), "prefix": str(prefix)},
    )
    cfg.save()
    return cfg, install, prefix


def _saved(cfg):
    return json.loads(cfg.path.read_text())["profiles"].get("g")


def _remove(cfg, tmp_path, trees=BOTH):
    return removal.remove_game(
        cfg, "g", delete_trees=trees, applications_dir=tmp_path / "a", desktop_dir=tmp_path / "d"
    )


def test_a_third_attempt_still_finishes_the_uninstall(game, tmp_path, monkeypatch):
    cfg, install, prefix = game
    with monkeypatch.context() as patch:

        def refuse(*_a, **_k):
            raise PermissionError(13, "Permission denied")

        patch.setattr(removal, "_rmtree_safely", refuse)
        assert _remove(cfg, tmp_path).profile_kept
    assert _saved(cfg)["removal_pending"] == {
        "install_dir": str(install),
        "prefix": str(prefix),
    }
    result = _remove(cfg, tmp_path)
    assert not result.profile_kept, result.warnings
    assert _saved(cfg) is None and not prefix.exists()


def test_a_folder_that_came_back_is_recorded_only_when_asked_for(game):
    cfg, install, prefix = game
    install.mkdir()
    removal.record_pending(cfg, "g", ["prefix"])
    assert cfg.profiles["g"]["removal_pending"] == {"prefix": str(prefix)}


def test_a_refused_attempt_keeps_the_earlier_record(game, tmp_path, monkeypatch):
    cfg, _install, _prefix = game
    before = dict(cfg.profiles["g"]["removal_pending"])
    answers = iter([None, "the game is running"])  # it starts between the two checks
    monkeypatch.setattr(removal, "_running_problem", lambda *_a: next(answers))
    assert _remove(cfg, tmp_path, ["prefix"]).refused
    assert _saved(cfg)["removal_pending"] == before


def test_a_refused_attempt_in_the_window_keeps_it_too(game, qapp, monkeypatch):
    cfg, _install, _prefix = game
    before = dict(cfg.profiles["g"]["removal_pending"])
    monkeypatch.setattr(removal, "_running_problem", lambda *_a: "the game is running")
    monkeypatch.setattr("nadare.gui.main_window.QMessageBox.warning", lambda *a, **k: None)
    window = MainWindow(cfg)
    try:
        window._remove_game("g", False, ["prefix"])
        assert _wait_for(qapp, lambda: "g" not in window._busy)
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
    assert _saved(cfg)["removal_pending"] == before


def test_the_window_can_drop_the_entry_and_keep_the_prefix(game, qapp, monkeypatch):
    cfg, _install, prefix = game
    monkeypatch.setattr("nadare.gui.main_window.QMessageBox.warning", lambda *a, **k: None)
    window = MainWindow(cfg)
    try:
        window._remove_game("g", False, [])
        assert _wait_for(qapp, lambda: "g" not in window._busy)
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
    assert _saved(cfg) is None and prefix.is_dir()
