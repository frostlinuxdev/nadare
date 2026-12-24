# SPDX-License-Identifier: GPL-3.0-or-later
"""The game page's first screen is the key art, with the title and actions at its foot."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QColor, QFont, QPixmap
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.backends import Event, Status
from nadare.core.news import NewsResult
from nadare.gui import theme
from nadare.gui.game_view import GameView

pytestmark = pytest.mark.usefixtures("restyle_safe")

SIZES = [(1040, 800), (1360, 900), (2320, 1440)]


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def page(qapp):
    theme.register_fonts()
    old_font, old_sheet = qapp.font(), qapp.styleSheet()
    font = QFont("Inter")
    font.setPixelSize(13)
    qapp.setFont(font)
    qapp.setStyleSheet(theme.stylesheet())
    view = GameView()
    view.resize(1360, 900)
    view.set_profile("sample", {"backend": "wine", "title": "Sample game"})
    view.set_status(Status("installed", message="Ready to play"))
    view.show()
    settle(qapp)
    yield view
    view._timer.stop()
    view.close()
    view.deleteLater()
    settle(qapp)
    qapp.setFont(old_font)
    qapp.setStyleSheet(old_sheet)


def settle(qapp) -> None:
    for _ in range(5):
        qapp.processEvents()


def white(view, qapp) -> None:
    art = QPixmap(1920, 1080)
    art.fill(QColor("white"))
    view.hero.set_source(art)
    settle(qapp)


def top(view, widget) -> int:
    return widget.mapTo(view, QPoint(0, 0)).y()


def luminance(color: QColor) -> float:
    def channel(value: int) -> float:
        part = value / 255
        return part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(color.red())
        + 0.7152 * channel(color.green())
        + 0.0722 * channel(color.blue())
    )


@pytest.mark.parametrize("size", SIZES)
def test_the_first_screen_is_the_hero(page, qapp, size):
    page.resize(*size)
    settle(qapp)
    viewport = page.scroll.viewport()
    assert page.hero.pos() == QPoint(0, 0)
    assert page.hero.width() == viewport.width()
    assert page.hero.height() == viewport.height() - page._peek
    assert top(page, page.primary) > page.height() / 2


def test_art_covers_the_first_screen_edge_to_edge(page, qapp):
    before = page.scroll.widget().grab().toImage()
    white(page, qapp)
    after = page.scroll.widget().grab().toImage()
    right = page.hero.width() - 2
    for x, y in ((right, 150), (right, page.hero.height() // 2), (page.hero.width() // 2, 300)):
        assert after.pixelColor(x, y).lightness() > 180
        assert before.pixelColor(x, y).lightness() < 80


def test_art_stops_after_the_first_screen(page, qapp):
    page.set_news(NewsResult(items=[{"id": str(i), "title": f"News {i}"} for i in range(8)]))
    page.resize(1040, 700)
    white(page, qapp)
    content = page.scroll.widget()
    assert content.height() > page.scroll.viewport().height()
    image = content.grab().toImage()
    y = page.scroll.viewport().height() + 5
    assert image.pixelColor(3, y).lightness() < 60


def test_text_reads_over_white_art(page, qapp):
    white(page, qapp)
    image = page.scroll.widget().grab().toImage()
    for widget in (page.title, page.detail_label):
        place = widget.mapTo(page.scroll.widget(), QPoint(0, 0))
        background = image.pixelColor(place.x() - 3, place.y() + widget.height() // 2)
        ratio = (1.0 + 0.05) / (luminance(background) + 0.05)
        assert ratio >= 4.5, f"{widget.objectName()}: {ratio:.2f}"


def test_settings_is_an_icon_beside_the_other_actions(page, qapp):
    assert page.settings.text() == ""
    assert not page.settings.icon().isNull()
    assert page.settings.accessibleName() == page.settings.toolTip() == "Settings"
    assert (theme.ICONS_DIR / "gear.svg").is_file()
    row = {
        top(page, w) + w.height() // 2
        for w in (page.primary, page.logs, page.settings, page.more_button)
    }
    assert max(row) - min(row) <= 1, "the actions do not share one line"


def test_a_download_keeps_its_progress_on_the_first_screen(page, qapp):
    before = top(page, page.primary)
    page.set_busy("install")
    page.append_event(Event("step", "Downloading game files"))
    page.append_event(Event("progress", "install: 1 GiB / 3 GiB", progress=0.3))
    settle(qapp)
    assert page.progress_frame.isVisible()
    assert top(page, page.progress_frame) + page.progress_frame.height() <= page.height()
    assert page.scroll.verticalScrollBar().value() == 0
    # The main button is where the pointer already is: progress appears above it.
    assert top(page, page.primary) == before
    assert top(page, page.progress_frame) < before


def test_opening_the_output_makes_room_for_it(page, qapp):
    page.append_line("one line")
    page._set_console_expanded(True)
    settle(qapp)
    bottom = top(page, page.console) + page.console.height()
    assert page.console.height() >= 160
    assert bottom <= page.height()


def test_the_pause_icon_is_light_on_the_dark_button(page):
    image = page.pause_button.icon().pixmap(22, 22).toImage()
    solid = [
        image.pixelColor(x, y)
        for x in range(image.width())
        for y in range(image.height())
        if image.pixelColor(x, y).alpha() > 200
    ]
    assert solid and min(color.lightness() for color in solid) > 180
