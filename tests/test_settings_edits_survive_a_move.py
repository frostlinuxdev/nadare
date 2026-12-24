# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Unsaved Settings edits stay unsaved edits when the game's folder changes under the form."""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6 import sip
from PyQt6.QtCore import QThreadPool
from PyQt6.QtWidgets import QApplication

from nadare.core import gamefolders, pairedmove, pairedstorage
from nadare.core import relink as relink_core
from nadare.core.config import Config
from nadare.gui.disk_space_panel import DiskSpacePanel
from nadare.gui.settings import SettingsPage


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def page(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(DiskSpacePanel, "refresh", lambda self: None)
    monkeypatch.setattr(SettingsPage, "_refresh_prefix_lock", lambda self, *a, **k: None)
    old = tmp_path / "old"
    config = Config.load(tmp_path / "config.json")
    config.add_profile(
        "sample",
        backend="wine",
        title="Sample",
        prefix=str(old),
        exe_name=str(old / "drive_c" / "Game.exe"),
    )
    config.save()
    widget = SettingsPage()
    widget.load(config, "sample")
    yield widget
    if not sip.isdeleted(widget):
        widget.deleteLater()
    qapp.processEvents()


def _move(page, new, **more):
    plan = relink_core.Relink(changes={"prefix": str(new), **more})
    assert page._commit_relink(page._config, "sample", plan)


def test_an_edited_title_still_counts_as_unsaved(page, tmp_path):
    page.title.setText("My name")
    _move(page, tmp_path / "new")
    assert page._option_widgets["prefix"].text() == str(tmp_path / "new")
    assert page.title.text() == "My name"
    assert page._has_unsaved_changes()


def test_an_edited_app_setting_is_saved_after_the_move(page, tmp_path):
    before = page.inhibit_sleep.isChecked()
    page.inhibit_sleep.setChecked(not before)
    _move(page, tmp_path / "new")
    with page._config.edit_settings("sample") as draft:
        page._store_app_settings(draft.settings)
    assert page._config.data["inhibit_sleep"] is (not before)


def test_a_move_alone_leaves_nothing_unsaved(page, tmp_path):
    _move(page, tmp_path / "new")
    assert not page._has_unsaved_changes()


def test_another_path_that_moved_along_is_shown_too(page, tmp_path):
    """Otherwise the next Save writes the old path back."""
    moved = str(tmp_path / "new" / "drive_c" / "Game.exe")
    page.title.setText("My name")
    _move(page, tmp_path / "new", exe_name=moved)
    assert page._option_widgets["exe_name"].text() == moved


def test_a_path_being_edited_keeps_the_typed_text(page, tmp_path):
    page._option_widgets["exe_name"].setText("Other.exe")
    _move(page, tmp_path / "new", exe_name=str(tmp_path / "new" / "drive_c" / "Game.exe"))
    assert page._option_widgets["exe_name"].text() == "Other.exe"
    assert page._has_unsaved_changes()


def test_resetting_stray_folders_keeps_the_edits(page, tmp_path, monkeypatch):
    def reset(config, name):
        config.profiles[name]["prefix"] = str(tmp_path / "home")
        return ["prefix"]

    monkeypatch.setattr(gamefolders, "reset_stray", reset)
    page.title.setText("My name")
    page._reset_stray()
    assert page._option_widgets["prefix"].text() == str(tmp_path / "home")
    assert page.title.text() == "My name"
    assert page._has_unsaved_changes()


def test_resetting_stray_folders_without_edits_shows_the_new_folder(page, tmp_path, monkeypatch):
    def reset(config, name):
        config.profiles[name]["prefix"] = str(tmp_path / "home")
        return ["prefix"]

    monkeypatch.setattr(gamefolders, "reset_stray", reset)
    page._reset_stray()
    assert page._option_widgets["prefix"].text() == str(tmp_path / "home")
    assert not page._has_unsaved_changes()


def test_moving_game_and_prefix_apart_keeps_the_edits(page, qapp, tmp_path, monkeypatch):
    config, new = page._config, tmp_path / "apart"

    def execute(cfg, move, **_kwargs):
        cfg.profiles["sample"]["prefix"] = str(new)
        return SimpleNamespace(renamed_steps=[1], copied_steps=[], kept_originals=())

    said: list[str] = []
    monkeypatch.setattr(pairedmove, "execute", execute)
    monkeypatch.setattr(page, "_confirm_moved", said.append)
    step = SimpleNamespace(
        role=pairedstorage.ROLE_PREFIX, source=tmp_path / "old", destination=new
    )
    move = SimpleNamespace(
        steps=[step], unchanged_role=None, prefix_path=new, install_path=tmp_path / "game"
    )
    page.title.setText("My name")
    page._run_paired_move(config, "sample", move)
    QThreadPool.globalInstance().waitForDone(10_000)
    for _ in range(20):
        qapp.processEvents()
    assert said
    assert page._option_widgets["prefix"].text() == str(new)
    assert page.title.text() == "My name"
    assert page._has_unsaved_changes()
