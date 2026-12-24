# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A news title cut to its lines is cut again when the text size changes."""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication

from nadare.gui.game_view_parts.shared import ElidedLabel

TITLE = "Version 3.1 maintenance notice with rewards for every player who signs in this week"


@pytest.fixture
def label():
    app = QApplication.instance() or QApplication([])
    widget = ElidedLabel(TITLE, max_lines=2)
    widget.resize(260, 60)
    widget.show()
    app.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()


def _fits(widget: ElidedLabel) -> bool:
    lines = widget.text().split("\n")
    metrics = widget.fontMetrics()
    return len(lines) <= 2 and all(
        metrics.horizontalAdvance(line) <= widget.width() for line in lines
    )


def test_a_bigger_font_cuts_the_title_again(label) -> None:
    assert _fits(label)
    font = label.font()
    font.setPixelSize(30)
    label.setFont(font)
    assert _fits(label), label.text()


def test_a_smaller_font_shows_more_of_the_title(label) -> None:
    font = label.font()
    font.setPixelSize(30)
    label.setFont(font)
    label.resize(261, 60)
    big = label.text()
    font.setPixelSize(8)
    label.setFont(font)
    assert len(label.text()) > len(big)


def test_a_style_sheet_change_cuts_the_title_again(label) -> None:
    label.setStyleSheet("font-size: 30px;")
    assert _fits(label), label.text()
