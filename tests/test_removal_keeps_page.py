# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A removal that ends in the background leaves the page the player is on alone."""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QApplication, QMessageBox

from nadare.core.config import Config
from nadare.gui.main_window import PAGE_GAME, PAGE_LIBRARY, PAGE_SETTINGS, PAGE_STORE, MainWindow

DONE = SimpleNamespace(
    warnings=[], profile_kept=False, removed_dirs=["x"], removed_shortcuts=[], kept=[]
)


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.add_profile("alpha", backend="wine", title="Alpha")
    config.add_profile("beta", backend="wine", title="Beta")
    config.save()
    win = MainWindow(config)
    win.controller.start = lambda profile, op, payload=None: True
    monkeypatch.setattr(win, "_removal_changed_nothing", lambda result: False)
    win._busy["alpha"] = "remove"
    yield win
    win.close()
    win.deleteLater()
    app.processEvents()


def test_unsaved_settings_of_another_game_stay_open(window):
    window.open_game("beta")
    window.open_settings()
    window._on_game_removed("alpha", DONE)
    assert "alpha" not in window.config.profiles
    assert window.stack.currentIndex() == PAGE_SETTINGS
    assert window._current_profile == "beta"


def test_another_game_or_the_store_stays_open(window):
    window.open_game("beta")
    window._on_game_removed("alpha", DONE)
    assert window.stack.currentIndex() == PAGE_GAME
    assert window._current_profile == "beta"


def test_the_store_stays_open(window):
    window.show_store()
    window._on_game_removed("alpha", DONE)
    assert window.stack.currentIndex() == PAGE_STORE


@pytest.mark.parametrize("settings", [False, True])
def test_the_page_of_the_removed_game_closes(window, settings):
    window.open_game("alpha")
    if settings:
        window.open_settings()
    window._on_game_removed("alpha", DONE)
    assert window.stack.currentIndex() == PAGE_LIBRARY
    assert window._current_profile == ""


def test_a_steam_game_that_could_not_be_saved_is_gone_before_the_box(window, monkeypatch):
    before = set(window.config.profiles)
    monkeypatch.setattr(window, "_ask_steam_tile", lambda title: True)
    seen = []

    def failing_save():
        raise OSError("disk full")

    monkeypatch.setattr(window.config, "save", failing_save)
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a: seen.append(set(window.config.profiles))
    )
    from nadare.core import steamstore

    kind = steamstore.store_games()[0].kind
    window._store_steam_install(kind)
    assert seen == [before]
    assert set(window.config.profiles) == before
