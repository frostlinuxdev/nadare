# SPDX-License-Identifier: GPL-3.0-or-later
"""Library cards are posters of one size, with the name and the state under the art."""

from datetime import UTC, datetime, timedelta

import pytest
from PyQt6.QtWidgets import QApplication, QScrollArea

from nadare.gui import library


def _profiles():
    now = datetime.now(UTC)
    out = {str(i): {"title": f"Game {i}"} for i in range(10)}
    for i in range(3):
        out[str(i)]["last_played"] = (now - timedelta(hours=i + 1)).isoformat()
    out["5"]["favourite"] = True
    return out


@pytest.fixture
def page(monkeypatch):
    app = QApplication.instance() or QApplication([])
    page = library.LibraryPage()
    requests = []
    monkeypatch.setattr(page._images, "request", lambda *a, **k: requests.append(a))
    page.requests = requests
    page.refresh(_profiles())
    page.add = library.AddGameCard()
    page._flow.addWidget(page.add)
    page.show()
    yield page
    page.close()
    page.deleteLater()
    app.processEvents()


def _settle(page, width):
    app = QApplication.instance()
    page.resize(width, 1000)
    for _ in range(5):
        app.processEvents()


@pytest.mark.parametrize("width", [700, 1280, 2560])
def test_every_card_is_one_size_and_none_runs_off_the_page(page, width):
    _settle(page, width)
    assert len({(c.width(), c.height()) for c in [*page._cards.values(), page.add]}) == 1
    assert page.findChild(QScrollArea).horizontalScrollBar().maximum() == 0


def test_the_name_and_state_sit_under_the_art(page):
    _settle(page, 1280)
    card = page._cards["7"]
    assert card.title_label.y() >= card.art.geometry().bottom()
    assert card.meta_label.y() >= card.title_label.geometry().bottom()
    assert card.rect().contains(card.meta_label.geometry())


def test_a_favourite_keeps_its_heart_beside_the_name(page):
    _settle(page, 1280)
    card = page._cards["5"]
    assert card.heart.geometry().right() < card.title_label.geometry().left()
    assert card.heart.y() == card.title_label.y()


def test_a_state_shows_as_a_badge_on_the_top_of_the_art(page):
    _settle(page, 1280)
    card = page._cards["7"]
    card.set_state("installing")
    assert card.badge.isVisibleTo(card) and card.badge.y() < card.height() // 2
    assert not card.new_pill.isVisibleTo(card)


def test_cards_ask_for_the_poster_before_the_wide_art(page, monkeypatch):
    monkeypatch.setattr(library, "recent_art_candidates", lambda p: ["WIDE:" + p["title"]])
    monkeypatch.setattr(library, "profile_art_candidates", lambda p: ["PORTRAIT:" + p["title"]])
    page.requests.clear()
    page.refresh({**_profiles(), "new": {"title": "Fresh"}})
    assert ["PORTRAIT:Fresh", "WIDE:Fresh"] in [list(r[0]) for r in page.requests]


def _bright(width, height):
    from PyQt6.QtGui import QColor, QPixmap

    pixmap = QPixmap(width, height)
    pixmap.fill(QColor("white"))
    return pixmap


@pytest.mark.parametrize("kind", ["card", "tile"])
def test_the_state_badge_is_solid_on_bright_art(kind):
    """A state badge stays readable on white art: an opaque pill sized to its text."""
    from nadare.gui import theme

    app = QApplication.instance() or QApplication([])
    if kind == "card":
        widget = library.GameCard("a", "Alpha")
    else:
        widget = library.RecentTile("a", "Alpha", "")
    widget.setStyleSheet(theme.stylesheet())
    widget.set_art(_bright(widget.width(), widget.height()))
    widget.set_state("installing")
    app.processEvents()
    badge = widget.badge
    assert badge.objectName() == "TileBadge" and badge.text()
    assert badge.width() < widget.width() * 3 // 4  # a pill, not a full-width line
    image = widget.grab().toImage()
    padding = image.pixelColor(badge.x() + 4, badge.geometry().center().y())
    beside = image.pixelColor(badge.geometry().right() + 6, badge.geometry().center().y())
    assert beside.lightness() > 200  # the art here is white
    assert padding.lightness() < 80  # and does not show through the pill
    widget.deleteLater()
    app.processEvents()
