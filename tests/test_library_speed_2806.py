# SPDX-License-Identifier: GPL-3.0-or-later
"""The Library builds its cards once, when opened, and keeps them when a game starts (#2806)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable", allow_module_level=True)

from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.gui import library
from nadare.gui.main_window import MainWindow

INSTALLED = Status(state="installed", version="1", running=False, message="")
RUNNING = Status(state="running", version="1", running=True, message="")
NOT_INSTALLED = Status(state="not_installed", version=None, running=False, message="")


def ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def built(monkeypatch):
    """The names of the games a grid card was built for."""
    names: list[str] = []
    real = library.GameCard.__init__

    def init(self, name, *args, **kwargs):
        names.append(name)
        real(self, name, *args, **kwargs)

    monkeypatch.setattr(library.GameCard, "__init__", init)
    return names


@pytest.fixture
def window(tmp_path, qapp, built):
    config = Config.load(tmp_path / "config.json")
    for name in ("alpha", "beta", "gamma"):
        config.add_profile(name, backend="wine", title=name.title())
    win = MainWindow(config)
    win._library_stale = True
    built.clear()
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


@pytest.fixture
def page(qapp):
    page = library.LibraryPage()
    yield page
    page.wait_for_images()
    page.close()
    page.deleteLater()
    qapp.processEvents()


def test_a_status_or_an_operation_does_not_build_the_hidden_grid(window, built):
    window._on_result("alpha", "status", INSTALLED)
    window._on_result("beta", "status", NOT_INSTALLED)
    window._on_busy("beta", "install", True)
    window.refresh_library()
    assert built == []


def test_opening_builds_each_card_once_in_its_section(window, built):
    window._on_result("alpha", "status", INSTALLED)
    window._on_result("beta", "status", NOT_INSTALLED)
    window._on_result("gamma", "status", INSTALLED)
    window._on_busy("beta", "install", True)
    window._ensure_library_cards()
    assert sorted(built) == ["alpha", "beta", "gamma"]
    page = window.library
    rest = {
        page._rest_flow.itemAt(i).widget().profile for i in range(page._rest_flow.count())
    }
    assert rest == {"beta"}
    assert page._card_widgets["beta"].badge.text() == "INSTALLING"
    window._on_busy("beta", "install", False)
    assert page._card_widgets["beta"].badge.text() == "NOT INSTALLED"


def test_starting_a_game_does_not_build_the_hidden_grid(window, built):
    window._on_result("alpha", "status", INSTALLED)
    window._on_result("alpha", "status", RUNNING)
    assert window.config.profiles["alpha"]["last_played"]
    assert built == []
    window._ensure_library_cards()
    assert [tile.profile for tile in window.library.recent_tiles] == ["alpha"]


def test_a_removed_game_leaves_no_status_for_a_new_one_of_that_name(window):
    window.library.set_state("alpha", NOT_INSTALLED)
    data = window.config.profiles.pop("alpha")
    window.refresh_library()
    window.config.profiles["alpha"] = data
    window.refresh_library()
    window._ensure_library_cards()
    assert "alpha" not in window.library._statuses


def test_a_started_game_keeps_every_card_and_leads_the_recent_strip(page, built):
    profiles = {
        "a": {"title": "A", "added_at": ago(1), "last_played": "", "favourite": False},
        "b": {"title": "B", "last_played": ago(2), "favourite": True},
    }
    page.refresh(profiles)
    cards = dict(page._cards)
    assert not cards["a"].new_pill.isHidden()
    built.clear()

    profiles["a"]["last_played"] = ago(0)
    page.refresh(profiles)
    assert built == []
    assert page._cards == cards
    assert [tile.profile for tile in page.recent_tiles] == ["a", "b"]
    assert cards["a"].new_pill.isHidden()

    profiles["a"]["last_played"] = ""  # the start failed: its history is taken back
    page.refresh(profiles)
    assert built == []
    assert [tile.profile for tile in page.recent_tiles] == ["b"]
    assert not cards["a"].new_pill.isHidden()


def test_a_started_game_still_opens_and_shows_its_state_on_the_new_tile(page):
    profiles = {"a": {"title": "A"}, "b": {"title": "B"}}
    page.refresh(profiles)
    page.set_state("a", RUNNING)
    profiles["a"]["last_played"] = ago(0)
    page.refresh(profiles)
    (tile,) = page.recent_tiles
    assert tile.badge.text() == page._cards["a"].badge.text() != ""
    opened = []
    page.open_game.connect(opened.append)
    tile.open_requested.emit("a")
    assert opened == ["a"]
