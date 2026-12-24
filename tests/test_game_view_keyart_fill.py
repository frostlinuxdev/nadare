# SPDX-License-Identifier: GPL-3.0-or-later
"""Key art fills an empty page without moving the fixed-height hero (#1742)."""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from PyQt6.QtCore import QPoint
from PyQt6.QtGui import QColor, QPainter, QPixmap
from PyQt6.QtWidgets import QApplication

from nadare.core.backends import Status
from nadare.core.news import NewsResult
from nadare.gui import theme
from nadare.gui.game_view import FIRST_SCREEN_PEEK, GameView
from nadare.gui.images import ImageLoader


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def artwork():
    art = QPixmap(1600, 900)
    art.fill(QColor("#eedda0"))
    painter = QPainter(art)
    for x in range(0, 1600, 100):
        painter.fillRect(x, 0, 50, 900, QColor("#70b9db"))
    painter.end()
    return art


@contextmanager
def page(qapp, monkeypatch, news=False):
    def request(self, candidates, width, height, callback, **kwargs):
        callback(artwork() if candidates == ["fixture-keyart"] else None)

    monkeypatch.setattr(ImageLoader, "request", request)
    view = GameView()
    view.setStyleSheet(theme.stylesheet())
    view.resize(1280, 900)
    view.set_profile("sample", {"backend": "wine", "title": "Sample game"})
    view.set_status(Status("installed"))
    view.set_media("fixture-keyart")
    if news:
        view.set_news(
            NewsResult(
                items=[
                    {
                        "id": "1",
                        "title": "Update",
                        "summary": "Publisher news",
                        "published_at": 1_700_000_000_000,
                        "image": None,
                        "url": "https://example.invalid/news",
                    }
                ]
            )
        )
    view.show()
    for _ in range(5):
        qapp.processEvents()
    try:
        yield view
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def launch_rect(view):
    return (
        view.primary.mapTo(view, QPoint()).x(),
        view.primary.mapTo(view, QPoint()).y(),
        view.primary.width(),
        view.primary.height(),
    )


def tail_pixels(view):
    content = view.scroll.widget()
    image = content.grab().toImage()
    ratio = image.devicePixelRatio()
    hero = view.hero.geometry()
    return [
        image.pixelColor(round(x * ratio), round(y * ratio)).rgba()
        for x in (hero.center().x(), hero.right() - 20)
        for y in (content.height() * 2 // 3, content.height() - 50)
    ]


def test_no_news_art_fills_the_page_to_its_bottom(qapp, monkeypatch):
    with page(qapp, monkeypatch) as view:
        assert view.news_frame.isHidden()
        assert view.hero.height() >= view.scroll.viewport().height()
        painted = tail_pixels(view)
        before = launch_rect(view)
        view.hero.set_source(None)
        qapp.processEvents()
        plain = tail_pixels(view)
        assert all(a != b for a, b in zip(painted, plain, strict=True)), (
            "the art stops above the bottom of the page"
        )
        view.set_media("fixture-keyart")
        view.set_news(NewsResult(items=[{"id": "1", "title": "News"}]))
        qapp.processEvents()
        assert launch_rect(view) == before


def test_news_changes_neither_the_first_screen_art_nor_the_page_below_it(qapp, monkeypatch):
    def pixels(view, spots):
        image = view.scroll.widget().grab().toImage()
        ratio = image.devicePixelRatio()
        return [image.pixelColor(round(x * ratio), round(y * ratio)).rgba() for x, y in spots]

    with page(qapp, monkeypatch) as view:
        width, height = view.hero.width(), view.hero.height()
        art = [(x, y) for x in (2, width - 30) for y in (30, height // 2, height - 30)]
        without_news = pixels(view, art)
        launch = launch_rect(view)
    with page(qapp, monkeypatch, news=True) as view:
        assert not view.news_frame.isHidden()
        assert launch_rect(view) == launch
        assert pixels(view, art) == without_news
        content = view.scroll.widget()
        content.setMinimumHeight(1400)  # a long feed: the page goes on past the window
        qapp.processEvents()
        below = [(2, height + FIRST_SCREEN_PEEK + 4), (2, content.height() - 20)]
        painted = pixels(view, below)
        view.hero.set_source(None)
        qapp.processEvents()
        assert pixels(view, below) == painted
