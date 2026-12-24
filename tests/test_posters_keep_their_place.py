# SPDX-License-Identifier: GPL-3.0-or-later
"""The Store and the Library keep no room for a scroll bar, so posters do not jump.

A bar that appears once the list is long takes width from the page: every poster shrank and
moved a moment after the Store opened, and again when a search made the list short.
"""

import pytest
from PyQt6.QtWidgets import QScrollArea

from nadare.gui.library import LibraryPage
from nadare.gui.store import StorePage


@pytest.mark.parametrize("name", ["store", "library"])
def test_a_long_list_takes_no_width_for_its_scroll_bar(qtbot, name):
    page = {"store": StorePage, "library": LibraryPage}[name]()
    qtbot.addWidget(page)
    page.resize(1100, 640)
    page.show()
    area = page.findChild(QScrollArea, "StoreScroll" if name == "store" else "LibraryScroll")
    area.widget().setFixedHeight(3000)
    qtbot.waitUntil(lambda: area.verticalScrollBar().maximum() > 0)
    assert area.viewport().width() == area.width()
    handle = page.scroll_handle
    assert handle.isVisible() and handle.parentWidget() is area
    area.widget().setFixedHeight(100)
    qtbot.waitUntil(lambda: not handle.isVisible())
    assert area.viewport().width() == area.width()
