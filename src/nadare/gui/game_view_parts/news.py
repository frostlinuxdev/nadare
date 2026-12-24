# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The news cards under the game.

Split out of :mod:`nadare.gui.game_view`; the code is unchanged.
"""

from __future__ import annotations

import time
from typing import Any

from PyQt6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QWidget

from ...core import maintenance
from ...core.backends import (
    supports_news,
)
from ..i18n import tr
from ..theme import scaled, set_state_property
from .shared import (
    NewsCard,
)

#: The longest the maintenance line goes without a fresh look at the clock.
_RECHECK_MS = 6 * 3600 * 1000
#: Rounds of layout until the news stands still: section, card, picture and title.
_LAYOUT_ROUNDS = 4


class NewsStrip(QWidget):
    """The newest articles as small pictures at the foot of the first screen."""

    TILE, GAP, MOST = 180, 12, 3

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.tiles: list[NewsCard] = []
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(scaled(self.GAP))

    @classmethod
    def count_for(cls, room: int) -> int:
        """How many tiles fit in ``room`` pixels."""
        gap = scaled(cls.GAP)
        return max(0, min(cls.MOST, (room + gap) // (scaled(cls.TILE) + gap)))

    @classmethod
    def width_for(cls, count: int) -> int:
        """How wide ``count`` tiles are, with the gaps between them."""
        return max(0, count * (scaled(cls.TILE) + scaled(cls.GAP)) - scaled(cls.GAP))

    def set_tiles(self, tiles: list[NewsCard]) -> None:
        for tile in self.tiles:
            self._row.removeWidget(tile)
            tile.setParent(None)
            tile.deleteLater()
        self.tiles = tiles
        for tile in tiles:
            tile.setFixedWidth(scaled(self.TILE))
            self._row.addWidget(tile, 0, Qt.AlignmentFlag.AlignTop)

    def show_first(self, count: int) -> None:
        for index, tile in enumerate(self.tiles):
            tile.setVisible(index < count)
        self.setVisible(bool(self.tiles) and count > 0)


class NewsMixin:
    """Mixin for :class:`GameView`; see the module text."""

    def _news_columns(self) -> int:
        """Four columns for a very wide window, three for a wide one, two for a
        medium one, else one.

        The news grid sits inside the page next to the fixed-width navigation
        sidebar, so the breakpoints are applied to the surrounding window rather
        than to the slightly narrower grid viewport.
        """
        window = self.window()
        width = window.width() if window is not None else self.width()
        if width >= 1700:
            return 4
        if width >= 1000:
            return 3
        if width >= 640:
            return 2
        return 1

    def _relayout_news(self) -> None:
        """Reflow the news cards into the responsive grid."""
        while self.news_grid.count():
            self.news_grid.takeAt(0)
        self.news_columns = self._news_columns()
        for column in range(8):
            self.news_grid.setColumnStretch(column, 0)
        for column in range(self.news_columns):
            self.news_grid.setColumnStretch(column, 1)
        for index, card in enumerate(self.news_rows):
            row, column = divmod(index, self.news_columns)
            self.news_grid.addWidget(card, row, column, Qt.AlignmentFlag.AlignTop)

    def set_news(self, result: Any) -> None:
        """Render up to eight official news items from a ``NewsResult``."""
        items = list(getattr(result, "items", []) or [])[:8]
        available = bool(getattr(result, "available", True))
        key = (
            self._profile,
            available,
            # Every field a card shows, or a re-dated or re-categorised article keeps its old
            # values after a silent refresh (#975).
            tuple(
                (
                    item.get("id"),
                    item.get("title"),
                    item.get("image_path"),
                    item.get("url"),
                    item.get("category"),
                    item.get("published_at"),
                )
                for item in items
            ),
        )
        if items and self.news_rows and key == self._news_key:
            self._refresh_maintenance(items)
            return  # a silent refresh with the same items: keep the cards, no flash
        self._clear_news()
        self._news_key = key
        for item in items:
            card = NewsCard(item, self.news_frame, loader=self.images, fallback=self._news_fallback)
            card.clicked.connect(self._open_external)
            self.news_rows.append(card)
        tiles = []
        for item in items[: NewsStrip.MOST]:
            tile = NewsCard(
                item,
                self.news_strip,
                loader=self.images,
                fallback=self._news_fallback,
                compact=True,
            )
            tile.clicked.connect(self._open_external)
            tiles.append(tile)
        self.news_strip.set_tiles(tiles)
        if self.news_rows:
            self.news_hint.setVisible(False)
            self.news_reason.setVisible(False)
            self.news_retry.setVisible(False)
            self._set_news_visible(True)
            self._relayout_news()
        else:
            has_feed = supports_news(str(self._profile_data.get("backend") or ""))
            self.news_hint.setText("News unavailable")
            self.news_hint.setVisible(True)
            self.news_reason.setText(
                "There is no news to show right now."
                if available
                else "Nadare could not reach the publisher's news feed. "
                "Check your connection, then try again."
            )
            self.news_reason.setVisible(True)
            self.news_retry.setVisible(has_feed)
            # Nothing to show: hide the section entirely only when the backend
            # has no feed at all; otherwise keep the reason and Retry, plus the log.
            self._set_news_visible(available or has_feed)
        self._refresh_maintenance(items)
        self._settle_news()

    def _settle_news(self) -> None:
        """Bring the new cards to their final place before anything is painted.

        A card's height follows its width (the picture, a title on two lines), so placing
        them takes a few rounds of layout. Left to the event loop, the page was painted in
        between and the news visibly dropped into place.
        """
        if not self.isVisible():
            return  # laid out in full when the page is shown
        for _ in range(_LAYOUT_ROUNDS):
            QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)

    # ---- server maintenance line (#2155) -------------------------------------
    def _build_maintenance_pill(self) -> QLabel:
        """The hidden pill; information only, Play is never blocked by it."""
        self.maintenance_pill = QLabel("")
        self.maintenance_pill.setObjectName("Pill")
        set_state_property(self.maintenance_pill, "warn")
        self.maintenance_pill.setToolTip(
            tr("From the publisher's news. Play still works; the game may refuse to start.")
        )
        self.maintenance_pill.setVisible(False)
        self._maintenance_items: list[dict[str, Any]] = []
        self._maintenance_timer = QTimer(self)
        self._maintenance_timer.setSingleShot(True)
        self._maintenance_timer.timeout.connect(lambda: self._refresh_maintenance())
        return self.maintenance_pill

    def _refresh_maintenance(
        self, items: list[dict[str, Any]] | None = None, now_ms: int | None = None
    ) -> None:
        """Show the current window, checked against the clock every time; a timer
        runs again at its next start or end, so the line never outlives the window."""
        if items is not None:
            self._maintenance_items = list(items)
        now = int(time.time() * 1000) if now_ms is None else now_ms
        window = maintenance.current(self._maintenance_items, now)
        self._maintenance_timer.stop()
        if window is None:
            self.maintenance_pill.setText("")
            self.maintenance_pill.setVisible(False)
            return
        self.maintenance_pill.setText(maintenance.label(window, now))
        self.maintenance_pill.setVisible(True)
        wait = maintenance.next_change(window, now) or _RECHECK_MS
        # Again a second after the change, and at least every 6 h (the date in the text).
        self._maintenance_timer.start(min(wait + 1000, _RECHECK_MS))

    def _set_news_visible(self, shown: bool) -> None:
        """Remember the wanted visibility; the section stays hidden during an
        operation so the progress bar and output get the room."""
        self._news_shown = bool(shown)
        self.news_frame.setVisible(self._news_shown and self._busy_op is None)
        self._sync_news_strip()

    def _clear_news(self) -> None:
        for card in self.news_rows:
            card.setParent(None)
            card.deleteLater()
        self.news_rows = []
        self.news_strip.set_tiles([])
        self._news_key = None
        self._refresh_maintenance([])
        if getattr(self, "news_grid", None) is not None:
            while self.news_grid.count():
                self.news_grid.takeAt(0)
        self.news_hint.setVisible(True)
        self.news_reason.clear()
        self.news_reason.setVisible(False)
        self.news_retry.setVisible(False)
        self._set_news_visible(False)
