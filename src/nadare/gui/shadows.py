# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The shadows posters cast on the page."""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QPainter, QPixmap
from PyQt6.QtWidgets import QWidget

from .theme import scaled


def _shadow(size: QSize, radius: int, spread: int) -> QPixmap:
    """A soft dark rounded box, ``spread`` larger than ``size`` on every side."""
    out = QPixmap(size.width() + 2 * spread, size.height() + 2 * spread)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 22))
    for step in range(0, spread, 2):
        box = QRectF(out.rect()).adjusted(step, step, -step, -step)
        around = radius + spread - step
        painter.drawRoundedRect(box, around, around)
    painter.end()
    return out


class CastShadows(QObject):
    """Paints a shadow on ``floor`` under the picture of every card lying on it.

    One painted picture for all cards: a graphics effect on each would redraw the card, words
    included, off screen at every change.

    ``floor`` has to reach past the posters by the shadow's width: nothing is painted outside it.
    """

    SPREAD, DROP, RADIUS = 20, 9, 12

    def __init__(self, floor: QWidget, pictures: Callable[[], list[QWidget]]) -> None:
        super().__init__(floor)
        self._floor, self._pictures = floor, pictures
        self._made: dict[tuple[int, int], QPixmap] = {}
        self._lying: list[QRect] = []
        floor.installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt naming
        if event.type() == QEvent.Type.Paint and obj is self._floor:
            self._paint(event.rect())
        return False

    def _paint(self, dirty: QRect) -> None:
        spread = scaled(self.SPREAD)
        painter = QPainter(self._floor)
        lying = []
        for picture in self._pictures():
            if not picture.isVisible() or picture.size().isEmpty():
                continue
            size = (picture.width(), picture.height())
            if size not in self._made:
                if len(self._made) > 24:
                    self._made.clear()  # sizes from before the window was resized
                self._made[size] = _shadow(picture.size(), scaled(self.RADIUS), spread)
            shadow = self._made[size]
            at = picture.mapTo(self._floor, QPoint(0, 0)) + QPoint(
                -spread, scaled(self.DROP) - spread
            )
            lying.append(QRect(at, shadow.size()))
            if dirty.intersects(lying[-1]):
                painter.drawPixmap(at, shadow)
        painter.end()
        if lying != self._lying:
            # A moved or hidden poster repaints only its own place, not where its shadow was.
            self._lying = lying
            self._floor.update()


__all__ = ["CastShadows"]
