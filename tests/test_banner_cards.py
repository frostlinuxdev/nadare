# SPDX-License-Identifier: GPL-3.0-or-later
"""The event banners look like the news under them: rounded pictures on a panel."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QApplication, QFrame

from nadare.gui import theme
from nadare.gui.game_view import BannerStrip, _BannerCard

RED = QColor(200, 30, 30)


@pytest.fixture(scope="module")
def qapp():
    """With the app's own style sheet: a rule meant for another widget can match a card."""
    app = QApplication.instance() or QApplication([])
    old = app.styleSheet()
    app.setStyleSheet(theme.stylesheet())
    yield app
    app.setStyleSheet(old)


@pytest.fixture
def picture(tmp_path):
    def make(width=720, height=340):
        pixmap = QPixmap(width, height)
        pixmap.fill(RED)
        path = tmp_path / f"{width}x{height}.png"
        assert pixmap.save(str(path))
        return str(path)

    return make


def _painted(card):
    out = QPixmap(card.size())
    out.fill(Qt.GlobalColor.transparent)
    card.render(out, flags=card.RenderFlag.DrawChildren)
    return out.toImage()


def test_a_banner_picture_has_rounded_corners(qapp, picture):
    card = _BannerCard(picture(), "https://example.invalid/e")
    image = _painted(card)
    right, bottom = image.width() - 1, image.height() - 1
    for x, y in ((0, 0), (right, 0), (0, bottom), (right, bottom)):
        assert image.pixelColor(x, y).alpha() == 0
    assert image.pixelColor(right // 2, bottom // 2) == RED


def test_a_banner_has_an_outline_over_its_picture(qapp, picture):
    image = _painted(_BannerCard(picture(), ""))
    assert image.pixelColor(image.width() // 2, 0) != RED


def test_a_banner_keeps_the_shape_of_its_picture(qapp, picture):
    card = _BannerCard(picture(720, 340), "")
    assert card.width() / card.height() == pytest.approx(720 / 340, abs=0.02)


def test_the_banners_sit_on_a_panel_like_the_news(qapp, picture):
    strip = BannerStrip()
    strip.set_banners([{"image_path": picture(), "url": ""}])
    assert isinstance(strip, QFrame)
    margins = strip.layout().contentsMargins()
    assert (margins.left(), margins.right()) == (16, 16)
