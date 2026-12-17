# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Game page art, banners and wrapping labels (#2322)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from PyQt6.QtCore import QEvent, QObject, QPoint, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..images import ImageLoader
from .shared import _make_keyboard_link

if TYPE_CHECKING:
    from ..game_view import GameView


#: Operation banner height (px).
_BANNER_H = 110

#: The backing behind the header's small lines over key art (#2427): dark enough that the
#: meta line and the notice read on the brightest art, painted only behind those lines.
HERO_BACKING = QColor(10, 14, 22, 215)
#: Link colour in the hero notice; the palette's link blue is too dark on the backing (#2427).
HERO_LINK = "#8fbcff"
_BACKING_PAD_X, _BACKING_PAD_Y = 7, 2


class HeroCard(QFrame):
    """The game hero panel: an optional full-bleed image under a dark gradient.

    The gradient runs left-to-right so the title and primary button (which sit
    in the left column) stay readable over busy official key art.  Without an
    image it paints exactly like the plain ``Hero`` card.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Hero")
        self._source: QPixmap | None = None
        #: ``(source key, width, height)`` and the cropped pixmap painted for it.
        self._cropped_key: tuple[int, int, int] | None = None
        self._cropped: QPixmap | None = None
        #: Labels painted over the art that get a dark backing (#2427).
        self._backed: list[QWidget] = []

    def set_backed(self, widgets: list[QWidget]) -> None:
        """Paint a dark backing behind ``widgets`` whenever they show text over the art."""
        self._backed = list(widgets)
        for widget in self._backed:
            widget.installEventFilter(self)
        self.update()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt naming
        if event.type() in (
            QEvent.Type.Show,
            QEvent.Type.Hide,
            QEvent.Type.Move,
            QEvent.Type.Resize,
        ):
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
        self.update()
        if isinstance(self.parentWidget(), _GamePage):
            self.parentWidget().update()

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

    def _background_height(self) -> int:
        page = self.parentWidget()
        if isinstance(page, _GamePage) and page.extends_art():
            bottom = page.layout().contentsMargins().bottom()
            return max(self.height(), page.height() - self.y() - bottom)
        return self.height()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        painter = QPainter(self)
        self._paint_background(painter)
        painter.end()

    def _paint_background(self, painter: QPainter) -> None:
        if self._source is None:
            return
        width, height = self.width(), self._background_height()
        if width <= 1 or height <= 1:
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, width, height), 16, 16)
        painter.setClipPath(path)
        key = (self._source.cacheKey(), width, height)
        if self._cropped is None or self._cropped_key != key:
            scaled = self._source.scaled(
                width,
                height,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = max(0, (scaled.width() - width) // 2)
            y = max(0, (scaled.height() - height) // 2)
            self._cropped = scaled.copy(x, y, width, height)
            self._cropped_key = key
        painter.drawPixmap(0, 0, self._cropped)
        # Three scrims, the way the official launchers treat key art: a corner wash that keeps
        # the left column readable without flattening the whole picture, a foot band under the
        # action row, and a light top band under the header buttons. The art stays the subject.
        wash = QLinearGradient(0, height, width * 0.82, 0)
        wash.setColorAt(0.0, QColor(6, 8, 12, 236))
        wash.setColorAt(0.42, QColor(6, 8, 12, 168))
        wash.setColorAt(1.0, QColor(6, 8, 12, 0))
        painter.fillRect(0, 0, width, height, wash)
        foot = QLinearGradient(0, height * 0.6, 0, height)
        foot.setColorAt(0.0, QColor(6, 8, 12, 0))
        foot.setColorAt(1.0, QColor(6, 8, 12, 196))
        painter.fillRect(0, 0, width, height, foot)
        top = QLinearGradient(0, 0, 0, 96)
        top.setColorAt(0.0, QColor(6, 8, 12, 130))
        top.setColorAt(1.0, QColor(6, 8, 12, 0))
        painter.fillRect(0, 0, width, height, top)
        self._paint_backings(painter)
        painter.setPen(QPen(QColor(255, 255, 255, 26), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(0.5, 0.5, width - 1, height - 1), 15.5, 15.5)

    def _paint_backings(self, painter: QPainter) -> None:
        """A dark band under each line of backed labels that show text (#2427).

        The scrims fade out toward the top right, where the meta line and the notice run, so
        on bright art those lines nearly vanished. Labels on one line share one band, so the
        meta line reads as one strip, not a row of boxes of different heights.
        """
        bands: list[QRectF] = []
        for widget in self._backed:
            if not widget.isVisibleTo(self) or not getattr(widget, "text", lambda: "x")():
                continue
            origin = widget.mapTo(self, QPoint(0, 0))
            rect = QRectF(
                origin.x() - _BACKING_PAD_X,
                origin.y() - _BACKING_PAD_Y,
                widget.width() + 2 * _BACKING_PAD_X,
                widget.height() + 2 * _BACKING_PAD_Y,
            )
            for i, band in enumerate(bands):
                if rect.top() < band.bottom() and band.top() < rect.bottom():
                    bands[i] = band.united(rect)
                    break
            else:
                bands.append(rect)
        for band in bands:
            shape = QPainterPath()
            shape.addRoundedRect(band, 8, 8)
            painter.fillPath(shape, HERO_BACKING)


class _GamePage(QWidget):
    """Continue the hero's painting into spare space without stretching its layout."""

    def __init__(self, view: GameView) -> None:
        super().__init__()
        self._view = view
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    def extends_art(self) -> bool:
        return hasattr(self._view, "news_frame") and self._view.news_frame.isHidden()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        if not self.extends_art():
            return
        hero = self._view.hero
        painter = QPainter(self)
        painter.translate(hero.pos())
        hero._paint_background(painter)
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
        self.setObjectName("Banner")
        self._url = url
        if url:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(url)
            _make_keyboard_link(self, "QLabel#Banner", "Open the announcement in your browser")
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

class BannerStrip(QWidget):
    """A slim horizontally-scrolling strip of official operation banners."""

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
        outer.setContentsMargins(0, 0, 0, 0)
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


def _text_shadow(label: QLabel) -> None:
    """A tight dark halo behind ``label``'s text, for text drawn over key art."""
    effect = QGraphicsDropShadowEffect(label)
    effect.setBlurRadius(10)
    effect.setOffset(0, 1)
    effect.setColor(QColor(0, 0, 0, 230))
    label.setGraphicsEffect(effect)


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
