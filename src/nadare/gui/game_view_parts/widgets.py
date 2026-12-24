# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Game page art, banners and wrapping labels (#2322)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from PyQt6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..images import ImageLoader
from ..theme import ACCENT, BORDER_HI, LINE, PANEL_2
from .shared import _make_keyboard_link

if TYPE_CHECKING:
    from ..game_view import GameView
    from ..library_cards import FlowLayout


#: Operation banner height (px).
_BANNER_H = 110
_BANNER_RADIUS = 10

#: The colour of the scrims over the art.
_INK = (5, 7, 11)


#: How much of the page below shows in a window too narrow for the small news.
FIRST_SCREEN_PEEK = 56


class HeroCard(QFrame):
    """The game hero panel: an optional full-bleed image under a dark gradient.

    The gradient runs left-to-right so the title and primary button (which sit
    in the left column) stay readable over busy official key art.  Without an
    image it paints exactly like the plain ``Hero`` card.
    """

    source_changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Hero")
        self._source: QPixmap | None = None
        #: ``(source key, width, height)`` and the cropped pixmap painted for it.
        self._cropped_key: tuple[int, int, int] | None = None
        self._cropped: QPixmap | None = None
        #: The top of the text over the art, and the line of facts under it (#2427).
        self._text_top: QWidget | None = None
        self._facts: FlowLayout | None = None
        #: Width of the art left of the page, under the window's icon rail.
        self.art_inset = 0

    def set_text_block(self, top: QWidget, facts: FlowLayout) -> None:
        """Where the text over the art starts, so the scrims reach behind all of it."""
        self._text_top, self._facts = top, facts
        top.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt naming
        if event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
            self._art_changed()
        return super().eventFilter(watched, event)

    def _art_changed(self) -> None:
        self.update()
        if isinstance(self.parentWidget(), _GamePage):
            self.parentWidget().update()

    def set_source(self, source: QPixmap | None) -> None:
        self._source = source if (source is not None and not source.isNull()) else None
        self._cropped_key = None
        self._cropped = None
        self._art_changed()
        self.source_changed.emit()

    def source(self) -> QPixmap | None:
        return self._source

    def has_art(self) -> bool:
        return self._source is not None

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        """The height the layout needs at the current width, never less.

        The page keeps the hero at its size hint (a Maximum policy: spare height goes
        to the page below), so a hint that ignored button wrapping squeezed the copy
        column on a narrow page and the Sandbox switch drew over "Report a problem"
        (b29, Strinova installing). The card's height depends on its width: ask the
        layout for it.
        """
        hint = super().sizeHint()
        if self.width() > 0:
            needed = self.heightForWidth(self.width())
            if needed > hint.height():
                return QSize(hint.width(), needed)
        return hint

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Ask for a new height when the width changes.

        The height the card needs depends on how the buttons wrap, and the page keeps the
        card at its size hint. A hint reserved at the old width leaves a narrow page with
        the switches over the buttons, and a wide one with a bloated card.
        """
        super().resizeEvent(event)
        self.updateGeometry()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if isinstance(self.parentWidget(), _GamePage):
            self._paint_dots()  # the page paints the art, past this widget's foot
            return
        super().paintEvent(event)
        painter = QPainter(self)
        self._paint_art(painter, self.width(), self.height(), radius=16)
        painter.end()

    def _paint_dots(self) -> None:
        """A small dot between two facts on one line."""
        if self._facts is None or not self._facts.gaps:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(201, 209, 222, 150))
        for gap in self._facts.gaps:
            painter.drawEllipse(QPointF(gap), 1.8, 1.8)
        painter.end()

    def _paint_art(self, painter: QPainter, width: int, height: int, radius: int = 0) -> None:
        """The key art cropped to ``width`` x ``height``, under the scrims."""
        if self._source is None or width <= 1 or height <= 1:
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if radius:
            path = QPainterPath()
            path.addRoundedRect(QRectF(0, 0, width, height), radius, radius)
            painter.setClipPath(path)
        key = (self._source.cacheKey(), width, height)
        if self._cropped is None or self._cropped_key != key:
            scaled = self._source.scaled(
                width,
                height,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            # A banner much wider than the page: the title covers the left, so keep more of the
            # right, where such banners have their subject.
            share = 0.65 if self._source.width() > 2.2 * self._source.height() else 0.5
            x = max(0, round((scaled.width() - width) * share))
            # Faces sit in the upper half of key art: a flat window cuts more off the foot.
            y = max(0, round((scaled.height() - height) * 0.3))
            self._cropped = scaled.copy(x, y, width, height)
            self._cropped_key = key
        painter.drawPixmap(0, 0, self._cropped)
        # Two scrims: one from the left and a deeper one from the foot keep the title and the
        # actions readable. The top and the right side stay the picture.
        side = QLinearGradient(0, 0, width, 0)
        for stop, alpha in ((0.0, 0.72), (0.34, 0.25), (0.60, 0.0)):
            side.setColorAt(stop, _ink(alpha))
        painter.fillRect(0, 0, width, height, side)
        deep, end = self._foot_reach(height)
        foot = QLinearGradient(0, height, 0, height - end)
        foot.setColorAt(0.0, _ink(0.94))
        knee = deep / end
        # Past the text it eases out, so no edge shows on bright art.
        for step in range(9):
            part = step / 8
            foot.setColorAt(knee + (1 - knee) * part, _ink(0.66 * (1 - part) ** 2 * (1 + 2 * part)))
        painter.fillRect(0, 0, width, height, foot)

    def _foot_reach(self, height: int) -> tuple[float, float]:
        """How far up the foot scrim stays deep, and where it ends (px from the foot)."""
        deep, end = height * 0.26, height * 0.58
        if self._text_top is not None and self._text_top.isVisibleTo(self):
            top = self._text_top.mapTo(self, QPoint(0, 0)).y()
            deep = max(deep, height - top - self._text_top.height())
            end = max(end, deep + 2.2 * self._text_top.height())
        return deep, max(end, deep + 1)


def _ink(alpha: float) -> QColor:
    color = QColor(*_INK)
    color.setAlphaF(alpha)
    return color


class _GamePage(QWidget):
    """The scrolled page: paints the key art edge to edge behind the first screen."""

    def __init__(self, view: GameView) -> None:
        super().__init__()
        self._view = view
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        view = self._view
        painter = QPainter(self)
        # On under the strip of the page below that shows at the foot of the window.
        inset = view.hero.art_inset
        painter.translate(-inset, 0)
        view.hero._paint_art(painter, self.width() + inset, view.art_height())
        painter.end()


class _BannerCard(QLabel):
    """One clickable operation banner image, decoded off the GUI thread."""

    clicked = pyqtSignal(str)

    def __init__(
        self,
        image_path: str,
        url: str,
        parent: QWidget | None = None,
        loader: ImageLoader | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("EventBanner")
        self._url = url
        if url:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(url)
            _make_keyboard_link(self, "QLabel#EventBanner", "Open the announcement in your browser")
        # A fixed placeholder keeps the strip from jumping while the decode runs.
        self.setFixedSize(round(_BANNER_H * 16 / 9), _BANNER_H)
        if loader is not None:
            loader.request([str(image_path)], 2000, _BANNER_H, self._apply, crop=False)
        else:
            self._apply(QPixmap(str(image_path)))

    def _apply(self, pixmap: QPixmap | None) -> None:
        try:
            if pixmap is None or pixmap.isNull():
                return
            width = max(1, round(pixmap.width() * _BANNER_H / max(1, pixmap.height())))
            self.setPixmap(
                pixmap.scaled(
                    width,
                    _BANNER_H,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
            self.setFixedSize(width, _BANNER_H)
        except RuntimeError:
            return  # the card was removed by a fast profile switch

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt naming
        """The picture with round corners and an outline: a label paints it square."""
        focus = self.hasFocus()
        color = ACCENT if focus else BORDER_HI if self._url and self.underMouse() else LINE
        pen = 2 if focus else 1
        inset = pen / 2
        shape = QPainterPath()
        shape.addRoundedRect(
            QRectF(self.rect()).adjusted(inset, inset, -inset, -inset),
            _BANNER_RADIUS,
            _BANNER_RADIUS,
        )
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        painter.fillPath(shape, QColor(PANEL_2))
        painter.setClipPath(shape)
        if not self.pixmap().isNull():
            painter.drawPixmap(self.rect(), self.pixmap())
        painter.setClipping(False)
        painter.setPen(QPen(QColor(color), pen))
        painter.drawPath(shape)
        painter.end()

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().leaveEvent(event)
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if (
            self._url
            and event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.clicked.emit(self._url)
        super().mouseReleaseEvent(event)


    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._url and event.key() in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Space,
        ):
            self.clicked.emit(self._url)
            event.accept()
            return
        super().keyPressEvent(event)

class BannerStrip(QFrame):
    """A slim horizontally-scrolling strip of official operation banners, on a panel."""

    clicked = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None, loader: ImageLoader | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("BannerStrip")
        self._loader = loader
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("BannerScroll")
        self._scroll.setWidgetResizable(False)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(_BANNER_H + 14)
        container = QWidget()
        self._row = QHBoxLayout(container)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(10)
        self._scroll.setWidget(container)
        self._container = container
        outer = QVBoxLayout(self)
        # The 14 px kept for the scroll bar are part of the space under the pictures.
        outer.setContentsMargins(16, 16, 16, 2)
        outer.addWidget(self._scroll)
        self.setVisible(False)

    def set_banners(self, banners: list[dict]) -> None:
        while self._row.count():
            item = self._row.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        for banner in banners or []:
            path = banner.get("image_path") if isinstance(banner, dict) else None
            if not path:
                continue
            card = _BannerCard(
                str(path), str(banner.get("url") or ""), self._container, self._loader
            )
            card.clicked.connect(self.clicked.emit)
            self._row.addWidget(card)
        self._container.adjustSize()
        self.setVisible(self._row.count() > 0)


#: A run of text longer than this without a space gets break points (a pack file name).
_LONG_WORD = 28
_LONG_WORD_RE = re.compile(rf"\S{{{_LONG_WORD},}}")
_ZWSP = "\u200b"


def breakable(text: str) -> str:
    """``text`` with zero-width break points in long words, after ``_ - . /``.

    A word-wrapped label cannot break a word, so one long file name sets its minimum width
    and widens the whole page past the window (2026-11-20 user simulation).
    """

    def split(match: re.Match[str]) -> str:
        word = re.sub(r"([_\-./])", r"\1" + _ZWSP, match.group(0))
        # No separators at all: break every _LONG_WORD characters.
        return re.sub(rf"([^{_ZWSP}]{{{_LONG_WORD}}})(?=[^{_ZWSP}])", r"\1" + _ZWSP, word)

    return _LONG_WORD_RE.sub(split, text)


class _NotifyLabel(QLabel):
    """A label that says when its text changed, so the box around it can hide when empty."""

    text_changed = pyqtSignal()

    def setText(self, text: str) -> None:  # noqa: N802 - Qt override
        super().setText(breakable(text))
        self.text_changed.emit()

    def clear(self) -> None:
        super().clear()
        self.text_changed.emit()
