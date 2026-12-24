# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A blue glow with a game's art, faint, behind the plain pages."""

from __future__ import annotations

from PyQt6.QtCore import QObject, QPoint, QPointF, QRect, QSize, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPixmap, QRadialGradient
from PyQt6.QtWidgets import QStackedWidget, QWidget

from .theme import BG

#: How much of the art shows. The boxes on the pages are see-through, so it shows in them too.
STRENGTH = 0.20
#: Bright art is shown weaker: its average may add at most this much light (of 255).
_LIGHT = 17.0


#: The glow from the top left, brightest first: how far out, and its colour.
_GLOW = ((0.0, "#2b4a7f"), (0.36, "#15233c"), (0.75, "#0a0f19"), (1.0, "#070a11"))


def strength_for(art: QPixmap) -> float:
    """How strongly ``art`` may show, so text reads as well over bright art as over dark."""
    small = art.toImage().scaled(24, 24).convertToFormat(QImage.Format.Format_Grayscale8)
    total = sum(small.pixelColor(x, y).red() for x in range(24) for y in range(24))
    return min(STRENGTH, _LIGHT / max(1.0, total / 576))


class Ambient(QObject):
    """The picture behind the whole window; the rail and the pages each paint their part of it."""

    changed = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._source = QPixmap()
        self._made = QPixmap()

    def set_art(self, art: QPixmap | None) -> None:
        self._source = QPixmap() if art is None else art
        self._made = QPixmap()
        self.changed.emit()

    def paint(self, painter: QPainter, window: QSize, offset: QPoint) -> None:
        """Paint the part of the picture that starts at ``offset`` in a window of ``window``."""
        if self._made.size() != window:
            self._made = self._make(window)
        painter.drawPixmap(-offset, self._made)

    def _make(self, size: QSize) -> QPixmap:
        """The art over the whole window at one even strength, on the glow."""
        out = QPixmap(size)
        if size.isEmpty():
            return out
        out.fill(QColor(BG))
        width, height = size.width(), size.height()
        middle = QPointF(width * 0.20, -height * 0.06)
        glow = QRadialGradient(middle, max(width, height) * 1.05)
        for at, color in _GLOW:
            glow.setColorAt(at, QColor(color))
        painter = QPainter(out)
        painter.fillRect(out.rect(), glow)
        painter.end()
        if not self._source.isNull():
            art = self._source
            scale = max(size.width() / art.width(), size.height() / art.height())
            wide, tall = round(art.width() * scale), round(art.height() * scale)
            painter = QPainter(out)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.setOpacity(strength_for(art))
            painter.drawPixmap(
                QRect((size.width() - wide) // 2, round((size.height() - tall) * 0.2), wide, tall),
                art,
            )
            painter.end()
        return out


class PageStack(QStackedWidget):
    """The pages, over that picture."""

    def __init__(self, ambient: Ambient, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ambient = ambient
        ambient.changed.connect(self.update)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        window = self.window()
        painter = QPainter(self)
        self._ambient.paint(painter, window.size(), self.mapTo(window, QPoint(0, 0)))
        painter.end()
