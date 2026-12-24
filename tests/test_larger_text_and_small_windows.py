# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Nothing is cut or covered in the smallest window, or with a larger desktop text size."""

import pytest
from PyQt6.QtCore import QPoint, QRect, QThreadPool
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.gui import library, store, theme
from nadare.gui.settings import SettingsPage
from nadare.gui.settings_parts.sections import SectionList

GAMES = {
    "a": {"title": "Honkai: Star Rail", "last_played": "2026-12-20"},
    "b": {"title": "Wuthering Waves", "last_played": "2026-12-10"},
    "c": {"title": "Punishing: Gray Raven", "last_played": "2026-12-01"},
}


@pytest.fixture(params=[1.0, 1.35], ids=["stock", "large"])
def text(request, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(theme, "_font_scale", lambda: request.param)
    before = app.styleSheet()
    app.setStyleSheet(theme.stylesheet())
    yield request.param
    app.setStyleSheet(before)


def _settle():
    for _ in range(6):
        QApplication.instance().processEvents()


def _on(page, widget):
    return QRect(widget.mapTo(page, QPoint(0, 0)), widget.size())


@pytest.mark.parametrize("size", [(800, 504), (1200, 760), (1840, 1000)])
def test_the_large_game_stays_clear_of_the_name_above_it(text, size):
    page = library.LibraryPage()
    try:
        page.refresh(GAMES)
        for name in GAMES:
            page.set_state(name, Status("installed"))
        page.resize(*size)
        page.show()
        _settle()
        spot = page.spotlight
        assert spot.isVisible() and page.brand.isVisible()
        for tile in list(spot._tiles):
            height = spot.height()
            spot.show_game(tile.profile)
            _settle()
            # Going over the small tiles must not move the page.
            assert spot.height() == height
            brand, kicker, title = (_on(page, w) for w in (page.brand, spot.kicker, spot.title))
            assert kicker.top() - brand.bottom() >= theme.scaled(14)  # a gap one can see
            assert title.top() >= kicker.bottom()
            assert title.height() >= spot.title.heightForWidth(title.width())
            assert spot.when.y() >= spot.title.geometry().bottom()
    finally:
        page.wait_for_images()
        page.close()
        page.deleteLater()
        _settle()


def test_the_lines_under_a_poster_are_whole(text):
    cards = [library.GameCard("a", "Gray Raven", "direct-pgr")]
    cards.append(store._Poster("Gray Raven"))
    for card in cards:
        card.resize_tile(180)
        card.show()
        _settle()
        for label in (card.title_label, card.meta_label):
            assert label.height() >= label.fontMetrics().height(), label.objectName()
        assert card.meta_label.y() >= card.title_label.geometry().bottom()
        assert card.meta_label.geometry().bottom() < card.height()
        card.close()
        card.deleteLater()
    _settle()


def test_the_list_of_settings_sections_shows_whole_names(text):
    tabs = QTabWidget()
    area, body = QScrollArea(), QWidget()
    card = QFrame()
    QVBoxLayout(body).addWidget(card)
    area.setWidget(body)
    tabs.addTab(area, "App")
    side = SectionList(tabs, lambda: [(card, "Downloads and updates")])
    try:
        tabs.show()
        side.show()
        side.refresh()
        _settle()
        (button,) = side.buttons()
        assert button.width() >= button.sizeHint().width()
    finally:
        for widget in (side, tabs):
            widget.close()
            widget.deleteLater()
        _settle()


def test_a_games_settings_fit_the_smallest_window(text, tmp_path):
    config = Config.load(tmp_path / "config.json")
    config.add_profile("g", backend="direct-silverpalace", title="G")
    page = SettingsPage()
    try:
        page.load(config, "g")
        page.resize(800, 560)
        page.show()
        QThreadPool.globalInstance().waitForDone(5000)
        _settle()
        for index in range(page.tabs.count()):
            page.tabs.setCurrentIndex(index)
            _settle()
            area = page.tabs.widget(index)
            if isinstance(area, QScrollArea):
                assert area.horizontalScrollBar().maximum() == 0, page.tabs.tabText(index)
        # No folder is set, so there is no free space to tell and no empty line for it.
        assert not page.install_dir.text() and page.install_dir_free.isHidden()
    finally:
        page.close()
        page.deleteLater()
        _settle()
