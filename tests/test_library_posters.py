# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The library's one poster grid, its spotlight, and the faint art behind the other pages."""

import pytest
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QApplication

from nadare.core.backends import Status
from nadare.gui import ambient, library, posters


@pytest.fixture
def page():
    app = QApplication.instance() or QApplication([])
    page = library.LibraryPage()
    yield page
    page.wait_for_images()
    page.close()
    page.deleteLater()
    app.processEvents()


def _settle(page, width, height):
    page.resize(width, height)
    page.show()
    for _ in range(5):
        QApplication.instance().processEvents()


def test_favourites_come_first_in_their_group(page):
    page.refresh(
        {
            "a": {"title": "Alpha"},
            "b": {"title": "Bravo", "favourite": True},
            "c": {"title": "Charlie"},
            "d": {"title": "Delta", "favourite": True},
        }
    )
    assert list(page._cards) == ["b", "d", "a", "c"]
    for name in "abc":
        page.set_state(name, Status("installed"))
    page.set_state("d", Status("not_installed"))
    # A favourite that is not installed does not jump the installed games.
    assert list(page._cards) == ["b", "a", "c", "d"]
    assert page._cards["b"].heart.isVisibleTo(page._cards["b"])
    assert page._cards["d"].parent() is page._rest_container


def test_a_game_has_one_card(page):
    page.refresh({"a": {"title": "Alpha", "favourite": True}})
    assert len(page.findChildren(library.GameCard)) == 1


@pytest.mark.parametrize("width", [960, 1280, 1920, 2560])
def test_whole_posters_fill_the_row(page, width):
    page.refresh({str(i): {"title": f"Game {i}"} for i in range(14)})
    _settle(page, width, 900)
    room = page._container.width()
    cards = list(page._cards.values())
    first_row = [card for card in cards if card.y() == cards[0].y()]
    assert len(first_row) == posters.poster_columns(room)
    assert {card.width() for card in cards} == {posters.poster_width_for(room)}
    assert room - first_row[-1].geometry().right() < len(first_row) + 1


def test_a_whole_row_of_posters_shows_under_the_spotlight(page):
    page.refresh(
        {str(i): {"title": f"Game {i}", "last_played": "2026-11-17"} for i in range(8)}
    )
    _settle(page, 1180, 800)
    card = page._cards["0"]
    bottom = card.mapTo(page, card.rect().bottomLeft()).y()
    assert page.spotlight.isVisible() and bottom < page.height()


def _flat(level):
    art = QPixmap(64, 36)
    art.fill(QColor(level, level, level))
    return art


def test_bright_art_is_shown_weaker_than_dark_art():
    dark, bright = ambient.strength_for(_flat(30)), ambient.strength_for(_flat(230))
    assert dark == ambient.STRENGTH
    assert 0.02 < bright < dark
    # Black art must not divide by zero.
    assert ambient.strength_for(_flat(0)) == ambient.STRENGTH


def test_a_started_game_s_card_says_so_without_a_new_card(page):
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    card = library.GameCard("g", "Game", "wine", added_at=now)
    assert card._meta.startswith("Added") and not card.new_pill.isHidden()
    card.set_played(now)
    assert card._meta.startswith("Played") and card.new_pill.isHidden()
    card.set_state("not_installed")
    card.set_played(None)
    assert card._meta == "Not installed" and card.new_pill.isHidden()
