# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The list of cards beside the Settings tabs: one press jumps to a card.

It lists the cards of the open tab that are on show, and marks the one at the top of the view.
"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer
from PyQt6.QtWidgets import QPushButton, QScrollArea, QTabWidget, QVBoxLayout, QWidget

from ..theme import scaled, text_scaled

#: ``(card, its title)`` for every card of every tab, in page order.
Cards = Callable[[], list[tuple[QWidget, str]]]


class SectionList(QWidget):
    WIDTH = 228

    def __init__(self, tabs: QTabWidget, cards: Cards, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tabs, self._cards = tabs, cards
        self._entries: list[tuple[QWidget, QPushButton]] = []
        self._watched: set[QWidget] = set()
        self.setFixedWidth(text_scaled(self.WIDTH))
        self._column = QVBoxLayout(self)
        self._column.setContentsMargins(0, scaled(12), scaled(16), 0)
        self._column.setSpacing(scaled(2))
        self._column.addStretch(1)
        self._soon = QTimer(self)
        self._soon.setSingleShot(True)
        self._soon.setInterval(0)
        self._soon.timeout.connect(self.refresh)
        tabs.currentChanged.connect(lambda _index: self._soon.start())
        for index in range(tabs.count()):
            area = tabs.widget(index)
            if isinstance(area, QScrollArea):
                area.verticalScrollBar().valueChanged.connect(lambda _value: self._mark())

    def buttons(self) -> list[QPushButton]:
        return [button for _card, button in self._entries]

    def refresh(self) -> None:
        """List the open tab's cards again."""
        page = self._tabs.currentWidget()
        wanted = []
        for card, title in self._cards():
            if sip.isdeleted(card):
                continue
            if card not in self._watched:
                self._watched.add(card)
                card.installEventFilter(self)  # the page or the search shows and hides cards
            if page is not None and page.isAncestorOf(card) and not card.isHidden():
                wanted.append((card, title))
        area = self._area()
        if area is not None:
            wanted.sort(key=lambda entry: self._top_of(entry[0], area))
        if [(c, b.text()) for c, b in self._entries] != wanted:
            for _card, button in self._entries:
                button.hide()
                button.deleteLater()
            self._entries = []
            for card, title in wanted:
                button = QPushButton(title, self)
                button.setObjectName("SectionLink")
                button.setCheckable(True)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(lambda _checked=False, target=card: self._go(target))
                self._column.insertWidget(len(self._entries), button)
                self._entries.append((card, button))
        self._mark()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt naming
        if event.type() in (QEvent.Type.ShowToParent, QEvent.Type.HideToParent):
            self._soon.start()
        return False

    def _area(self) -> QScrollArea | None:
        page = self._tabs.currentWidget()
        return page if isinstance(page, QScrollArea) else None

    def _top_of(self, card: QWidget, area: QScrollArea) -> int:
        return card.mapTo(area.widget(), QPoint(0, 0)).y()

    def _go(self, card: QWidget) -> None:
        area = self._area()
        if area is None or sip.isdeleted(card):
            return
        area.verticalScrollBar().setValue(self._top_of(card, area) - scaled(12))
        self._check(card)  # the last cards cannot reach the top, yet the press meant this one

    def _mark(self) -> None:
        """Check the card at the top of the view; at the very end, the last one."""
        area = self._area()
        if area is None or not self._entries:
            return
        bar = area.verticalScrollBar()
        at = self._entries[0][0]
        for card, _button in self._entries:
            if not sip.isdeleted(card) and self._top_of(card, area) <= bar.value() + scaled(60):
                at = card
        if bar.maximum() > 0 and bar.value() == bar.maximum():
            at = self._entries[-1][0]
        self._check(at)

    def _check(self, card: QWidget) -> None:
        for each, button in self._entries:
            button.setChecked(each is card)


__all__ = ["SectionList"]
