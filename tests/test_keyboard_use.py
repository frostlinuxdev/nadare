# SPDX-License-Identifier: GPL-3.0-or-later
"""The window can be used with the keyboard: Tab leaves every field and shows where it is."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton, QScrollArea, QVBoxLayout, QWidget

from nadare.core.config import Config
from nadare.gui import posters, theme
from nadare.gui.settings import SettingsPage


def _walk(start: QWidget, limit: int = 80) -> list[QWidget]:
    """The widgets Tab visits from ``start`` until it comes round again."""
    start.setFocus()
    seen: list[QWidget] = []
    for _ in range(limit):
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        now = QApplication.focusWidget()
        if now is None or now in seen:
            break
        seen.append(now)
    return seen


def test_tab_leaves_the_search_box_of_nadares_own_settings(qapp, tmp_path):
    config = Config.load(tmp_path / "config.json")
    config.add_profile("sample", backend="wine")
    page = SettingsPage()
    try:
        page.resize(1100, 800)
        page.load_app_only(config)
        page.show()
        QTest.qWait(30)
        visited = _walk(page.search)
        tab = page.tabs.currentWidget()
        assert len([w for w in visited if tab.isAncestorOf(w)]) > 5
        assert all(w.isVisible() for w in visited)
        assert {b for b in page.sections.buttons() if b.isVisible()} <= set(visited)
        # A game's page has its tab bar back in the order.
        page.load(config, "sample")
        QTest.qWait(30)
        assert _walk(page.search)[0] is page.tabs.tabBar()
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()


def _differs_with_focus(window: QWidget, button: QPushButton, other: QPushButton) -> bool:
    other.setFocus()
    QApplication.processEvents()
    before = button.grab().toImage()
    button.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.processEvents()
    assert button.hasFocus()
    return button.grab().toImage() != before


@pytest.mark.parametrize("name", ["SectionLink", "Danger", "Primary", "GhostButton", "disc"])
def test_a_focused_button_looks_different(qapp, name):
    old = qapp.styleSheet()
    theme.apply_theme(qapp)
    window = QWidget()
    try:
        area = QScrollArea()
        area.setObjectName("GameScroll")
        area.setWidgetResizable(True)
        body = QWidget()
        column = QVBoxLayout(body)
        button = posters.PlayDisc("Sample", body) if name == "disc" else QPushButton("Text", body)
        if name == "disc":
            button.setFixedSize(44, 44)
        else:
            button.setObjectName(name)
        if name == "SectionLink":
            button.setCheckable(True)
            button.setChecked(True)
        other = QPushButton("Other", body)
        column.addWidget(button)
        column.addWidget(other)
        area.setWidget(body)
        QVBoxLayout(window).addWidget(area)
        window.resize(400, 300)
        window.show()
        window.activateWindow()
        QTest.qWait(30)
        assert _differs_with_focus(window, button, other)
    finally:
        window.close()
        window.deleteLater()
        qapp.setStyleSheet(old)
        qapp.processEvents()
