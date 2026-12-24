# SPDX-License-Identifier: GPL-3.0-or-later
"""Library design dimensions follow the app UI scale, including overlays and strips."""

import pytest
from PyQt6.QtCore import QRect
from PyQt6.QtWidgets import QApplication

from nadare.gui import library, theme
from nadare.gui.library import LibraryPage


@pytest.mark.parametrize("scale", [1.0, 1.5])
def test_library_controls_and_tiles_scale(monkeypatch, scale):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(theme, "UI_SCALE", scale)
    page = LibraryPage()
    try:
        page.refresh({"a": {"favourite": True, "last_played": "2026-11-17"}})
        available = round(1016 * scale)
        page._flow.setGeometry(QRect(0, 0, available, 1000))
        card = page._cards["a"]
        assert page.search.height() == theme.scaled(40)
        assert page.add_button.height() == theme.scaled(40)
        assert card.width() == library.card_width_for(available)
        assert card.art.height() == round(card.width() * 3 / 2)
        assert card.play_button.width() == theme.scaled(44)
        assert card.new_pill.height() == theme.scaled(20)
        tile = page.recent_tiles[0]
        assert tile.height() == round(tile.width() * 9 / 16)
    finally:
        page.wait_for_images()
        page.deleteLater()
        app.processEvents()
