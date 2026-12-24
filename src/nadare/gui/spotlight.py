# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The top of the Library: the last played games, one of them across the whole page."""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import QEasingCurve, QRect, Qt, QTimer, QVariantAnimation, pyqtSignal
from PyQt6.QtGui import QColor, QFontMetrics, QLinearGradient, QPainter, QPixmap
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QWidget

from .controls import ActionButton
from .i18n import tr
from .images import ImageLoader
from .posters import backdrop
from .theme import repolish, scaled

_SIDE, _TILE_GAP = 32, 12
#: The page's own colour: the picture fades into it.
_PAGE = (14, 14, 16)


class Spotlight(QFrame):
    """The game played last, large, with Play; the pointer on a small tile shows that one."""

    open_requested = pyqtSignal(str)
    play_clicked = pyqtSignal(str)

    FADE_MS = 220

    def __init__(self, images: ImageLoader, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Spotlight")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._images = images
        self._tiles: list[Any] = []
        self._paths: dict[str, list[str]] = {}
        self._art: dict[str, QPixmap] = {}
        self._current: Any = None
        self._before = QPixmap()
        self._mix = 1.0
        self.kicker = QLabel(tr("Continue playing"), self)
        self.kicker.setObjectName("SpotKicker")
        self.title = QLabel(self)
        self.title.setObjectName("SpotTitle")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setWordWrap(True)
        self.when = QLabel(self)
        self.when.setObjectName("SpotWhen")
        for label in (self.kicker, self.title, self.when):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.play = ActionButton("PLAY", self)
        self.play.setObjectName("Primary")
        self.play.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play.setFixedHeight(scaled(46))
        self.play.clicked.connect(self._act)
        self.shelf = QWidget(self)
        self.strip = QHBoxLayout(self.shelf)
        self.strip.setContentsMargins(0, 0, 0, 0)
        self.strip.setSpacing(scaled(_TILE_GAP))
        self._plain, self._plain_key = QPixmap(), None
        self._layer, self._layer_key = QPixmap(), None
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(self.FADE_MS)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade.valueChanged.connect(self._mixed)
        self._redecode = QTimer(self)
        self._redecode.setSingleShot(True)
        self._redecode.setInterval(150)
        self._redecode.timeout.connect(self._reload)
        self._page, self._head = scaled(1000), scaled(62)
        self.setFixedHeight(scaled(340))

    # ---- content -----------------------------------------------------------
    def add(self, tile: Any, paths: list[str]) -> None:
        self._tiles.append(tile)
        self._paths[tile.profile] = paths
        tile.pointed.connect(self.show_game)
        self.strip.addWidget(tile)

    def forget(self) -> None:
        self._tiles, self._paths, self._art, self._current = [], {}, {}, None

    def show_first(self) -> None:
        if self._tiles:
            self.show_game(self._tiles[0].profile)
        self._place()

    def show_game(self, profile: str) -> None:
        tile = next((t for t in self._tiles if t.profile == profile), None)
        if tile is None or tile is self._current:
            return
        if self._current is not None:
            self._before = self._picture()
            self._current.shown_on_top = False
            self._current.update()
        first = self._current is None
        self._current = tile
        tile.shown_on_top = True
        tile.update()
        self.sync(profile)
        self._load(profile)
        self._fade.stop()
        if first or not self.isVisible():
            self._mixed(1.0)
        else:
            self._fade.start()

    def sync(self, profile: str) -> None:
        """Take over a changed state from the small tile of ``profile``."""
        tile = self._current
        if tile is None or tile.profile != profile:
            return
        self.title.setText(tile._title)
        self.when.setText(tile.state_text or (f"Played {tile.when}" if tile.when else ""))
        self.play.setText("PLAY" if tile._ready else "OPEN")
        self.play.setAccessibleName(f"{'Play' if tile._ready else 'Open'} {tile._title}")
        self._place()

    def _act(self) -> None:
        if self._current is not None:
            signal = self.play_clicked if self._current._ready else self.open_requested
            signal.emit(self._current.profile)

    # ---- art ---------------------------------------------------------------
    def _load(self, profile: str) -> None:
        if profile in self._art or self.width() < 200:
            return

        def apply(pixmap: QPixmap | None) -> None:
            if pixmap is None or pixmap.isNull() or profile not in self._paths:
                return
            self._art[profile] = pixmap
            self.update()

        self._images.request(
            self._paths.get(profile, []), self.width(), self.height(), apply, cover=True
        )

    def _reload(self) -> None:
        self._art = {}
        if self._current is not None:
            self._load(self._current.profile)

    def _picture(self) -> QPixmap:
        if self._current is None:
            return QPixmap()
        found = self._art.get(self._current.profile)
        if found is not None:
            return found
        key = (self._current._title, self.size())
        if key != self._plain_key:
            self._plain, self._plain_key = backdrop(self.width(), self.height(), key[0]), key
        return self._plain

    def _mixed(self, value: float) -> None:
        self._mix = float(value)
        self.update()

    # ---- layout ------------------------------------------------------------
    def fit_to(self, page_height: int, head: int) -> None:
        """Take a third of the page, so a whole row of posters stays in sight.

        ``head`` is where the name and the search bar on the picture end: the text stays below.
        """
        self._page, self._head = page_height, head
        self._place()

    def _title_height(self, width: int) -> int:
        """The most any of the games needs, so going from one to the next moves nothing."""
        metrics = QFontMetrics(self.title.font())
        room = QRect(0, 0, width, 10_000)
        wrap = Qt.TextFlag.TextWordWrap.value
        names = [tile._title for tile in self._tiles] or [self.title.text()]
        return max(metrics.boundingRect(room, wrap, name).height() for name in names)

    def _fit_height(self, least: int) -> None:
        wanted = max(least, scaled(230), min(scaled(620), round(self._page * 0.34)))
        if wanted != self.height():
            self.setFixedHeight(wanted)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._place()
        self._redecode.start()

    def _place(self) -> None:
        side, gap = scaled(_SIDE), scaled(_TILE_GAP)
        room = self.width() - 2 * side
        tile = min(scaled(168), max(scaled(120), round(room * 0.14)))
        fit = max(0, min(len(self._tiles), int((room * 0.56 + gap) // (tile + gap))))
        # One small tile would only repeat the large picture.
        fit = 0 if fit < 2 else fit
        for index, item in enumerate(self._tiles):
            item.resize_tile(tile)
            item.setVisible(index < fit)
        shelf = fit * tile + max(0, fit - 1) * gap
        high = round(tile * 9 / 16)
        text = max(scaled(200), room - shelf - scaled(40))
        compact = self.width() < scaled(1000)
        if self.title.property("compact") != compact:
            self.title.setProperty("compact", compact)
            repolish(self.title)
        for label in (self.title, self.when, self.kicker):
            label.ensurePolished()
        when, kicker = self.when.sizeHint().height(), self.kicker.sizeHint().height()
        low = scaled(26) + self.play.height() + scaled(16) + when
        above = scaled(4) + kicker + scaled(4) + self._head + scaled(18)
        self._fit_height(low + self._title_height(text) + above)
        bottom = self.height() - scaled(26)
        self.shelf.setGeometry(side + room - shelf, bottom - high, shelf, high)
        self.shelf.setVisible(bool(fit))
        self.play.adjustSize()
        width = max(self.play.sizeHint().width(), scaled(132))
        y = bottom - self.play.height()
        self.play.setGeometry(side, y, width, self.play.height())
        y -= scaled(16) + when
        self.when.setGeometry(side, y, text, when)
        tall = max(1, self.title.heightForWidth(text))
        y -= tall + scaled(4)
        self.title.setGeometry(side, y, text, tall)
        y -= kicker + scaled(4)
        self.kicker.setGeometry(side, y, text, kicker)

    # ---- painting ----------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        key = (self.size(), self._picture().cacheKey()) if self._mix >= 1 else None
        if key is None or key != self._layer_key:
            self._layer, self._layer_key = self._render(), key
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._layer)
        painter.end()

    def _render(self) -> QPixmap:
        """The art with its shading; its lower edge is clear, so the page shows through."""
        layer = QPixmap(self.size())
        layer.fill(Qt.GlobalColor.transparent)
        painter = QPainter(layer)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self._mix < 1 and not self._before.isNull():
            self._paint_cover(painter, self._before)
            painter.setOpacity(self._mix)
        self._paint_cover(painter, self._picture())
        painter.setOpacity(1)
        wide, tall = self.width(), self.height()
        across = QLinearGradient(0, 0, wide * 0.7, 0)
        across.setColorAt(0, QColor(*_PAGE, 225))
        across.setColorAt(0.45, QColor(*_PAGE, 120))
        across.setColorAt(1, QColor(*_PAGE, 0))
        painter.fillRect(self.rect(), across)
        down = QLinearGradient(0, 0, 0, tall)
        down.setColorAt(0, QColor(*_PAGE, 90))
        down.setColorAt(0.3, QColor(*_PAGE, 0))
        down.setColorAt(0.55, QColor(*_PAGE, 40))
        down.setColorAt(1, QColor(*_PAGE, 120))
        painter.fillRect(self.rect(), down)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
        clear = QLinearGradient(0, 0, 0, tall)
        clear.setColorAt(0.6, QColor(0, 0, 0, 255))
        clear.setColorAt(1, QColor(0, 0, 0, 0))
        painter.fillRect(self.rect(), clear)
        painter.end()
        return layer

    def _paint_cover(self, painter: QPainter, art: QPixmap) -> None:
        if art.isNull():
            return
        scale = max(self.width() / art.width(), self.height() / art.height())
        wide, tall = round(art.width() * scale), round(art.height() * scale)
        # Faces sit in the upper part of key art.
        top = round((self.height() - tall) * 0.06)
        painter.drawPixmap(QRect((self.width() - wide) // 2, top, wide, tall), art)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        inside = self.rect().contains(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and inside and self._current is not None:
            self.open_requested.emit(self._current.profile)
        super().mouseReleaseEvent(event)
