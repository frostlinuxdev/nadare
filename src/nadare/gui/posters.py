# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The 2:3 poster the Library and the Store are made of: its size, its art and its layout."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any

from PyQt6.QtCore import (
    QEasingCurve,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QVariantAnimation,
)
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import QLabel, QPushButton, QWidget

from .theme import ACCENT, ACCENT_HI, ACCENT_INK, cover_pixmap, scaled, text_scaled

#: Design sizes (px, before the layout scale).
GAP, ROW_GAP, RADIUS = 20, 26, 12
#: Under the art: a gap, the name, the line below it.
_CAPTION_GAP, _NAME_H, _META_H = 10, 19, 17
#: The width a poster aims for, and from which page width on it may be larger.
_AIM, _AIM_WIDE, _WIDE_PAGE = 184, 208, 1700


def poster_columns(available: int) -> int:
    """How many posters share a row of ``available`` pixels: at least two."""
    aim = scaled(_AIM_WIDE if available >= scaled(_WIDE_PAGE) else _AIM)
    return max(2, round((available + scaled(GAP)) / (aim + scaled(GAP))))


def poster_width_for(available: int) -> int:
    """The width that makes whole posters fill the row."""
    columns = poster_columns(available)
    return max(scaled(96), (available - (columns - 1) * scaled(GAP)) // columns)


def art_height_for(width: int) -> int:
    return round(width * 3 / 2)


def caption_rects(width: int) -> tuple[QRect, QRect]:
    """Where the name and the line below it go, under the art of a poster ``width`` wide."""
    left, wide = scaled(2), width - scaled(4)
    name = QRect(left, art_height_for(width) + scaled(_CAPTION_GAP), wide, text_scaled(_NAME_H))
    return name, QRect(left, name.y() + name.height(), wide, text_scaled(_META_H))


def poster_height_for(width: int) -> int:
    """Art and the two lines of text under it."""
    meta = caption_rects(width)[1]
    return meta.y() + meta.height() + scaled(2)


@lru_cache(maxsize=512)
def _shape(path: str, _stamp: int) -> tuple[int, int]:
    size = QImageReader(path).size()
    return (size.width(), size.height()) if size.isValid() else (0, 0)


def art_shape(path: str) -> tuple[int, int]:
    """Width and height from the file's header, without decoding it. ``(0, 0)``: unreadable."""
    try:
        return _shape(path, os.stat(path).st_mtime_ns)
    except OSError:
        return (0, 0)


def portrait_first(paths: Iterable[str]) -> list[str]:
    """The same files, with the upright ones first: they fill a poster without losing half."""

    def rank(path: str) -> int:
        width, height = art_shape(path)
        return 0 if height > width > 0 else 1

    return sorted(dict.fromkeys(paths), key=rank)


def landscape_first(paths: Iterable[str]) -> list[str]:
    """The same files, with the wide ones first, for a picture that spans the page."""

    def rank(path: str) -> int:
        width, height = art_shape(path)
        return 0 if width > height > 0 else 1

    return sorted(dict.fromkeys(paths), key=rank)


def backdrop(width: int, height: int, seed: str) -> QPixmap:
    """A quiet two-tone picture for a game without art; its colour follows the name."""
    digest = hashlib.sha1(seed.encode("utf-8")).digest()
    hue = digest[0] / 256
    out = QPixmap(max(1, width), max(1, height))
    fall = QLinearGradient(0, 0, width * 0.5, height)
    fall.setColorAt(0, QColor.fromHsvF(hue, 0.52, 0.40))
    fall.setColorAt(1, QColor.fromHsvF((hue + 0.06) % 1, 0.60, 0.13))
    painter = QPainter(out)
    painter.fillRect(out.rect(), fall)
    glow = QRadialGradient(QPointF(width * 0.85, height * 0.12), max(width, height) * 0.6)
    glow.setColorAt(0, QColor.fromHsvF((hue + 0.92) % 1, 0.45, 0.75, 0.42))
    glow.setColorAt(1, QColor(0, 0, 0, 0))
    painter.fillRect(out.rect(), glow)
    painter.end()
    return out


def name_poster(width: int, height: int, title: str) -> QPixmap:
    """A poster for a game without art: its name, set large, on its own colour."""
    out = backdrop(width, height, title)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    pad = round(width * 0.09)
    room = QRect(pad, pad, width - 2 * pad, height - 2 * pad)
    flags = int(Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft)
    flags |= int(Qt.TextFlag.TextWordWrap)
    font = QFont("Inter Display")
    font.setWeight(QFont.Weight.Bold)
    size = max(12, round(width * 0.17))
    while True:
        font.setPixelSize(size)
        metrics = QFontMetrics(font)
        longest = max((metrics.horizontalAdvance(word) for word in title.split()), default=0)
        fits = metrics.boundingRect(room, flags, title).height() <= room.height() * 0.6
        if size <= 11 or (longest <= room.width() and fits):
            break
        size -= 1
    painter.setFont(font)
    painter.setPen(QColor(255, 255, 255, 235))
    painter.drawText(room, flags, title)
    painter.end()
    return out


class PlayDisc(QPushButton):
    """The round Play button on a picture."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__("▶", parent)
        self.setObjectName("QuickPlay")
        self.setAccessibleName(f"Play {title}")
        self.setToolTip(f"Play {title}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        lit = self.underMouse() or self.hasFocus()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT_HI if lit else ACCENT))
        painter.drawEllipse(self.rect())
        unit, middle = self.width() / 44, QPointF(self.rect().center()) + QPointF(0.5, 0.5)
        arrow = QPainterPath(middle + QPointF(-5 * unit, -8 * unit))
        arrow.lineTo(middle + QPointF(9 * unit, 0))
        arrow.lineTo(middle + QPointF(-5 * unit, 8 * unit))
        arrow.closeSubpath()
        ink = QColor(ACCENT_INK)
        pen = QPen(ink, 2 * unit)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(ink)
        painter.drawPath(arrow)
        painter.end()


class PosterArt(QLabel):
    """Rounded art with an edge that lights up; it grows a little under the pointer."""

    ZOOM, ZOOM_MS = 0.05, 170

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.dim = False
        self._raw = QPixmap()
        self._grown = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(self.ZOOM_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._grow)

    def show_art(self, source: Any, seed: str) -> None:
        if source is None or source.isNull():
            self._raw = name_poster(self.width(), self.height(), seed)
        else:
            self._raw = cover_pixmap(source, self.width(), self.height(), seed, radius=0)
        self.setPixmap(self._raw)

    def _grow(self, value: float) -> None:
        self._grown = float(value)
        self.update()

    def set_hover(self, hover: bool) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._grown)
        self._anim.setEndValue(1.0 if hover else 0.0)
        self._anim.start()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        card = self.parentWidget()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        box, radius = QRectF(self.rect()), scaled(RADIUS)
        path = QPainterPath()
        path.addRoundedRect(box, radius, radius)
        painter.setClipPath(path)
        more = self.ZOOM * self._grown / 2
        dx, dy = box.width() * more, box.height() * more
        painter.drawPixmap(box.adjusted(-dx, -dy, dx, dy), self._raw, QRectF(self._raw.rect()))
        if self.dim and self._grown < 1:
            painter.fillRect(self.rect(), QColor(7, 11, 18, round(120 * (1 - self._grown))))
        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        lit = bool(self.property("running")) or (card is not None and card.hasFocus())
        if lit:
            painter.setPen(QPen(QColor(ACCENT), scaled(2)))
            painter.drawRoundedRect(box.adjusted(1, 1, -1, -1), radius, radius)
        else:
            # Light falls from above: the upper edge catches it, the lower one hardly.
            edge = QLinearGradient(0, 0, 0, box.height())
            edge.setColorAt(0, QColor(255, 255, 255, 90 + round(110 * self._grown)))
            edge.setColorAt(0.35, QColor(255, 255, 255, 26 + round(90 * self._grown)))
            edge.setColorAt(1, QColor(255, 255, 255, 14 + round(80 * self._grown)))
            painter.setPen(QPen(QBrush(edge), 1))
            painter.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        painter.end()


def lay_out(items: list, rect: QRect, place: Callable[[Any, QRect], None] | None) -> int:
    """Put posters on a grid that fills ``rect``'s width; returns the height it takes."""
    if not items:
        return 0
    width, columns = poster_width_for(rect.width()), poster_columns(rect.width())
    size = QSize(width, poster_height_for(width))
    down = size.height() + scaled(ROW_GAP)
    for index, item in enumerate(items):
        if place is not None:
            left = rect.x() + (index % columns) * (width + scaled(GAP))
            place(item, QRect(left, rect.y() + (index // columns) * down, width, size.height()))
    return ((len(items) - 1) // columns) * down + size.height()
