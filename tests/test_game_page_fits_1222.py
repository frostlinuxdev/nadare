# SPDX-License-Identifier: GPL-3.0-or-later
"""The game page fits the smallest window with every row of its header shown.

The Language row's drop-down and button on one line made the page wider than the window, which
put the header's Settings and More buttons out of view.
"""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QPoint, QRect
from PyQt6.QtWidgets import QStyle, QStyleOptionButton

from nadare.gui.game_view import GameView
from nadare.gui.theme import apply_theme

# These tests restyle the whole app: end earlier tests' windows first (#1024).
pytestmark = pytest.mark.usefixtures("restyle_safe")

#: The smallest window (880) without the sidebar (208) and a scroll bar (12).
NARROWEST = 660


@pytest.fixture
def page(qapp):
    old = qapp.styleSheet()
    apply_theme(qapp)
    view = GameView()
    view.resize(NARROWEST, 700)
    view.show()
    yield view
    view.close()
    view.deleteLater()
    qapp.setStyleSheet(old)


def _on_page(view: GameView, widget) -> QRect:
    return QRect(widget.mapTo(view, QPoint(0, 0)), widget.size())


def _language(view: GameView) -> list:
    view.language_combo.addItem("English (from a third-party patcher, needs the original files)")
    view.external_btn.setText("Get the English translation")
    return [view.language_label, view.language_combo, view.external_btn]


def _patch(view: GameView) -> list:
    return [view.patch_switch, view.patch_update_btn]


def _graphics(view: GameView) -> list:
    view.graphics_combo.addItem("DirectX 12 (recommended for this game on this graphics card)")
    return [view.graphics_label, view.graphics_combo]


@pytest.mark.parametrize("row", [_language, _patch, _graphics])
def test_the_page_is_no_wider_than_its_view(qapp, page, row) -> None:
    shown = row(page)
    for widget in shown:
        widget.setVisible(True)
        widget.parentWidget().setVisible(True)  # a choice sits in a box with its label
    qapp.processEvents()

    view = page.scroll.viewport()
    assert page.scroll.widget().width() <= view.width()
    for widget in (*shown, page.settings, page.more_button):
        right = widget.mapTo(view, widget.rect().topRight()).x()
        assert right < view.width(), widget.objectName()
    for one in shown:
        for other in shown:
            assert one is other or not _on_page(page, one).intersects(_on_page(page, other))


def test_the_language_row_is_one_line_when_there_is_room(qapp, page) -> None:
    page.resize(1200, 700)
    shown = _language(page)
    for widget in shown:
        widget.setVisible(True)
        widget.parentWidget().setVisible(True)  # a choice sits in a box with its label
    qapp.processEvents()

    assert len({_on_page(page, widget).center().y() // 4 for widget in shown}) == 1
    assert page.language_combo.width() >= page.language_combo.sizeHint().width()


@pytest.mark.parametrize("row", [_language, _patch])
def test_a_button_on_the_switch_line_shows_its_whole_text(qapp, page, row) -> None:
    page.resize(1200, 700)
    shown = row(page)
    for widget in shown:
        widget.setVisible(True)
        widget.parentWidget().setVisible(True)
    qapp.processEvents()
    button = shown[-1]
    option = QStyleOptionButton()
    button.initStyleOption(option)
    room = button.style().subElementRect(
        QStyle.SubElement.SE_PushButtonContents, option, button
    )
    assert room.height() >= button.fontMetrics().height()
    assert room.width() >= button.fontMetrics().horizontalAdvance(button.text())
