# SPDX-License-Identifier: GPL-3.0-or-later
"""The text over the hero art stays readable on bright, busy key art (#2427).

On a light hero (Neverness to Everness) the PLAYING button, the meta line and the
notice with its links nearly disappeared. The page shades the art behind its text, so
every line must be readable over plain light art at any window width.
"""

import pytest
from PyQt6.QtCore import QPoint
from PyQt6.QtGui import QColor, QImage, QPixmap
from PyQt6.QtWidgets import QApplication, QFrame, QHBoxLayout, QPushButton

from nadare.core.backends import Status
from nadare.gui import theme
from nadare.gui.game_view import GameView

LIGHT_ART = QColor("#f4f6fa")


def luminance(c: QColor) -> float:
    def ch(v: int) -> float:
        x = v / 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    return 0.2126 * ch(c.red()) + 0.7152 * ch(c.green()) + 0.0722 * ch(c.blue())


def contrast(a: QColor, b: QColor) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def most_unlike(img: QImage, bg: QColor, x0: int, y0: int, x1: int, y1: int) -> QColor:
    best = bg
    for x in range(max(0, x0), min(img.width(), x1)):
        for y in range(max(0, y0), min(img.height(), y1)):
            c = img.pixelColor(x, y)
            if contrast(c, bg) > contrast(best, bg):
                best = c
    return best


@pytest.fixture
def app():
    application = QApplication.instance() or QApplication([])
    application.setStyleSheet(theme.stylesheet())
    return application


def test_playing_is_solid_over_light_art(app):
    frame = QFrame()
    frame.setObjectName("Hero")
    frame.setStyleSheet(f"QFrame#Hero {{ background: {LIGHT_ART.name()}; }}")
    row = QHBoxLayout(frame)
    playing = QPushButton("PLAYING")
    playing.setObjectName("Playing")
    playing.setEnabled(False)
    row.addWidget(playing)
    frame.resize(500, 90)
    frame.show()
    app.processEvents()
    img = frame.grab(playing.geometry()).toImage()
    bg = img.pixelColor(6, img.height() // 2)
    ink = most_unlike(img, bg, 0, 0, img.width(), img.height())
    frame.close()
    assert contrast(bg, LIGHT_ART) >= 3.0, "PLAYING is see-through over the art"
    assert contrast(ink, bg) >= 4.5, "PLAYING text is not readable on its own background"


LINES = (
    "title",
    "detail_label",
    "backend_label",
    "version_label",
    "choice_label",
    "account_label",
    "notice_label",
)


@pytest.mark.parametrize("width", [800, 1200, 1840, 2480])
@pytest.mark.parametrize("kind", ["direct-nte", "direct-bpsr", "launcher-nikke"])
def test_every_line_reads_over_light_art(app, kind, width):
    page = GameView()
    page.set_profile("g", {"backend": kind, "title": "Sample", "install_dir": "/games/sample"})
    page.set_status(Status("not_installed", message="Sample is not installed yet"))
    page.resize(width, 1000)
    page.show()
    app.processEvents()
    art = QPixmap(1920, 1080)
    art.fill(LIGHT_ART)
    page.hero.set_source(art)
    for _ in range(6):
        app.processEvents()
    img = page.scroll.widget().grab().toImage()
    unreadable, seen = [], 0
    for name in LINES:
        line = getattr(page, name)
        if not line.isVisible() or not line.text():
            continue
        seen += 1
        at = line.mapTo(page.scroll.widget(), QPoint(0, 0))
        right, bottom = at.x() + line.width(), at.y() + line.height()
        # The art is brightest at the end of the line, away from the shade.
        bg = img.pixelColor(right + 2, at.y() + line.height() // 2)
        ink = most_unlike(img, bg, at.x(), at.y(), right, bottom)
        if contrast(ink, bg) < 4.5:
            unreadable.append(f"{name}: {contrast(ink, bg):.2f}")
    page.close()
    page.deleteLater()
    assert seen >= 2
    assert not unreadable
