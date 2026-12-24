# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Painted controls shared by the game page and the icon rail.

They keep the plain Qt behaviour (keyboard, signals, ``text()``, accessibility) and only
change how a control looks, so code and tests keep talking to ordinary Qt widgets.
"""

from __future__ import annotations

import re

from PyQt6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import (
    QColor,
    QFontMetrics,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QWidget,
)

from .theme import ACCENT, ACCENT_HI, scaled, svg_icon

#: Text and icon colours over the key art.
TEXT_STRONG, TEXT_LINE, TEXT_SWITCH = "#f2f5fa", "#c9d1de", "#d3dae6"
#: What a coloured fact in the status line means; the words say the same.
FACT_COLORS = {"warn": "#ffc46b", "bad": "#ff9d9d", "info": "#8fbcff", "ok": ACCENT_HI}


def sentence_case(text: str) -> str:
    """``PLAY`` as ``Play``; text that is not all capitals stays as it is."""
    return text[:1] + text[1:].lower() if text.isupper() and len(text) > 1 else text


def tinted_pixmap(name: str, size: int, color: str | QColor) -> QPixmap:
    """The icon ``name`` in one colour, at twice the size for sharp displays."""
    pixmap = svg_icon(name, size * 2).pixmap(QSize(size * 2, size * 2), 1.0)
    painter = QPainter(pixmap)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pixmap.rect(), QColor(color))
    painter.end()
    pixmap.setDevicePixelRatio(2.0)
    return pixmap


def tinted_icon(name: str, size: int, color: str | QColor) -> QIcon:
    return QIcon(tinted_pixmap(name, size, color))


def paint_chevron(painter: QPainter, center: QPointF, size: float, color: QColor) -> None:
    """A light chevron pointing down, ``size`` px wide in its 24 unit box."""
    unit = size / 24
    pen = QPen(color, 2.0 * unit * 1.2)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath(center + QPointF(-6 * unit, -3 * unit))
    path.lineTo(center + QPointF(0, 3 * unit))
    path.lineTo(center + QPointF(6 * unit, -3 * unit))
    painter.drawPath(path)


def _paint_focus(painter: QPainter, rect: QRectF, radius: float) -> None:
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(ACCENT_HI), 2))
    painter.drawRoundedRect(rect, radius, radius)


class WrapLabel(QLabel):
    """A wrapped label with a widest line, asking for the height it needs at that width.

    A layout asks for the height at its own, larger width, which cut the last line off.
    """

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt naming
        return super().heightForWidth(min(width, self.maximumWidth()))


class WrapBox(QWidget):
    """A form field holding wrapped text, asking for the height it has at its own width.

    A form keeps a row at the size hint, and the hint of wrapped text is for a narrow column:
    two short lines stood in a tall empty row.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # A child timer goes with the box, so it cannot fire after the box is deleted.
        self._refit = QTimer(self)
        self._refit.setSingleShot(True)
        self._refit.setInterval(0)
        self._refit.timeout.connect(self.updateGeometry)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        hint = super().sizeHint()
        tall = self.heightForWidth(max(self.width(), hint.width()))
        return QSize(hint.width(), tall if tall > 0 else hint.height())

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            # Not now: the layout giving this width is still at work and would miss it.
            self._refit.start()


class ToggleSwitch(QCheckBox):
    """A check box drawn as a switch: the track fills and the knob moves when it is on."""

    TRACK = QSize(36, 20)
    GAP = 10

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("Toggle")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        self.ensurePolished()
        metrics = self.fontMetrics()
        text = self.text()
        width = scaled(self.TRACK.width()) + 4
        if text:
            width += scaled(self.GAP) + metrics.horizontalAdvance(text) + 2
        return QSize(width, max(scaled(self.TRACK.height()) + 4, metrics.height()))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return QSize(min(self.sizeHint().width(), scaled(120)), self.sizeHint().height())

    def hitButton(self, pos) -> bool:  # noqa: N802 - Qt naming
        return self.rect().contains(pos)

    def _track_left(self) -> float:
        return 2

    def _text_room(self, track: QRectF) -> QRect:
        left = round(track.right()) + scaled(self.GAP)
        return QRect(left, 0, self.width() - left, self.height())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self.isEnabled():
            painter.setOpacity(0.5)
        width, height = scaled(self.TRACK.width()), scaled(self.TRACK.height())
        track = QRectF(self._track_left(), (self.height() - height) / 2, width, height)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT if self.isChecked() else "#4a6390"))
        painter.drawRoundedRect(track, height / 2, height / 2)
        knob = height - 6
        left = track.right() - 3 - knob if self.isChecked() else track.left() + 3
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(QRectF(left, track.top() + 3, knob, knob))
        if self.hasFocus():
            _paint_focus(painter, track.adjusted(-1, -1, 1, 1), height / 2 + 1)
        room = self._text_room(track)
        painter.setPen(QColor("#ffffff" if self.underMouse() else TEXT_SWITCH))
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, room.width())
        painter.drawText(room, int(Qt.AlignmentFlag.AlignVCenter), text)
        painter.end()


class SettingSwitch(ToggleSwitch):
    """A setting's whole row: its words on the left, the switch at the right end."""

    TRACK = QSize(46, 26)

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setProperty("setting", True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        hint = super().sizeHint()
        return QSize(hint.width(), max(hint.height(), scaled(36)))

    def _track_left(self) -> float:
        return self.width() - scaled(self.TRACK.width()) - 2

    def _text_room(self, track: QRectF) -> QRect:
        return QRect(0, 0, max(0, round(track.left()) - scaled(self.GAP)), self.height())


class FlatCombo(QComboBox):
    """A combo box drawn as its value and a chevron, for a choice inside a line of text."""

    CHEVRON = 14

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("FlatCombo")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.currentIndexChanged.connect(lambda _index: self.updateGeometry())

    def shown_text(self) -> str:
        """The value alone: "(recommended)" helps in the open list, not in the line."""
        return re.sub(r"\s*\([^()]*\)$", "", self.currentText()) or self.currentText()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        self.ensurePolished()
        metrics = QFontMetrics(self.font())
        width = metrics.horizontalAdvance(self.shown_text()) + scaled(6 + self.CHEVRON) + 10
        return QSize(width, metrics.height() + 6)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return QSize(min(self.sizeHint().width(), scaled(90)), self.sizeHint().height())

    def showPopup(self) -> None:  # noqa: N802 - Qt naming
        view = self.view()
        if view is not None:
            # The list draws its rows in this box's font, which is larger than the one the
            # view's own hint is made with: measured by that hint, the longest choice was cut.
            metrics = QFontMetrics(self.font())
            longest = max(
                (metrics.horizontalAdvance(self.itemText(i)) for i in range(self.count())),
                default=0,
            )
            view.setMinimumWidth(max(self.width(), longest + scaled(64)))
        super().showPopup()

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt naming
        event.ignore()  # the page scrolls; a choice changes only on purpose

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self.isEnabled():
            painter.setOpacity(0.5)
        color = QColor("#ffffff")
        chevron = scaled(self.CHEVRON)
        room = self.width() - 8 - chevron - scaled(6)
        text = self.fontMetrics().elidedText(
            self.shown_text(), Qt.TextElideMode.ElideRight, room + 2
        )
        painter.setPen(color)
        painter.drawText(
            QRect(4, 0, room + 4, self.height()), int(Qt.AlignmentFlag.AlignVCenter), text
        )
        x = 4 + self.fontMetrics().horizontalAdvance(text) + scaled(6) + chevron / 2
        paint_chevron(painter, QPointF(x, self.height() / 2 + 1), chevron, color)
        if self.hasFocus():
            _paint_focus(painter, QRectF(self.rect()).adjusted(1, 1, -1, -1), 6)
        painter.end()


class ActionButton(QPushButton):
    """The page's main button: an icon and the action in sentence case.

    ``text()`` stays what the code set (capitals), so what a click does is still read from it.
    """

    ICON, GAP, PAD = 20, 12, 28
    #: Which icon goes with which object name and first word; anything else has none.
    PLAY, FETCH = ("PLAY",), ("INSTALL", "UPDATE", "DOWNLOAD", "RESUME")

    def display_text(self) -> str:
        return sentence_case(self.text())

    def glyph(self) -> str:
        words = self.text().split()
        if self.objectName() != "Primary" or not words:
            return ""
        if words[0] in self.PLAY:
            return "play"
        return "download" if words[0] in self.FETCH else ""

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        self.ensurePolished()
        width = self.fontMetrics().horizontalAdvance(self.display_text()) + 2 * scaled(self.PAD)
        if self.glyph():
            width += scaled(self.ICON + self.GAP)
        height = max(super().sizeHint().height(), self.minimumHeight())
        return QSize(max(width, self.minimumWidth()), height)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return self.sizeHint()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        option.icon = QIcon()
        painter = QPainter(self)
        style = self.style()
        style.drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        group = QPalette.ColorGroup.Active if self.isEnabled() else QPalette.ColorGroup.Disabled
        color = self.palette().color(group, QPalette.ColorRole.ButtonText)
        glyph = self.glyph()
        icon, gap = (scaled(self.ICON), scaled(self.GAP)) if glyph else (0, 0)
        text = self.display_text()
        width = self.fontMetrics().horizontalAdvance(text)
        x = (self.width() - icon - gap - width) / 2
        if glyph == "play":
            unit = icon / 24
            top = (self.height() - icon) / 2
            path = QPainterPath(QPointF(x + 7 * unit, top + 5 * unit))
            path.lineTo(x + 19 * unit, top + 12 * unit)
            path.lineTo(x + 7 * unit, top + 19 * unit)
            path.closeSubpath()
            pen = QPen(color, 1.8 * unit)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(color)
            painter.drawPath(path)
        elif glyph:
            place = QPointF(x, (self.height() - icon) / 2)
            painter.drawPixmap(place, tinted_pixmap(glyph, icon, color))
        painter.setPen(color)
        painter.drawText(
            QRectF(x + icon + gap, 0, width + 4, self.height()),
            int(Qt.AlignmentFlag.AlignVCenter),
            text,
        )
        painter.end()


class MoreButton(QPushButton):
    """A button that opens a menu: its label and a light chevron."""

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        hint = super().sizeHint()
        return QSize(hint.width() + scaled(24), hint.height())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        painter = QPainter(self)
        self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        group = QPalette.ColorGroup.Active if self.isEnabled() else QPalette.ColorGroup.Disabled
        color = self.palette().color(group, QPalette.ColorRole.ButtonText)
        width = self.fontMetrics().horizontalAdvance(self.text())
        x = (self.width() - width - scaled(24)) / 2
        painter.setPen(color)
        painter.drawText(
            QRectF(x, 0, width + 4, self.height()),
            int(Qt.AlignmentFlag.AlignVCenter),
            self.text(),
        )
        center = QPointF(x + width + scaled(16), self.height() / 2 + 1)
        paint_chevron(painter, center, scaled(16), color)
        painter.end()


class FactLabel(QLabel):
    """One plain fact of the status line, elided when the line has no room for it."""

    def display_text(self) -> str:
        return sentence_case(self.text()).replace(" · ", "  ·  ")

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        self.ensurePolished()
        metrics = self.fontMetrics()
        return QSize(metrics.horizontalAdvance(self.display_text()) + 3, metrics.height() + 2)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return QSize(min(self.sizeHint().width(), scaled(60)), self.sizeHint().height())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setPen(QColor(FACT_COLORS.get(str(self.property("state") or ""), TEXT_LINE)))
        text = self.fontMetrics().elidedText(
            self.display_text(), Qt.TextElideMode.ElideRight, self.width()
        )
        painter.drawText(self.rect(), int(Qt.AlignmentFlag.AlignVCenter), text)
        painter.end()


class ScrollHandle(QWidget):
    """A thin scroll handle drawn over ``area``, which keeps no room for a scroll bar.

    It is there only while there is something to scroll to, and it can be dragged.
    """

    WIDTH, MARGIN, LEAST = 10, 4, 48

    def __init__(self, area: QAbstractScrollArea) -> None:
        super().__init__(area)
        area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._bar = area.verticalScrollBar()
        self._drag: tuple[float, int] | None = None
        self._bar.rangeChanged.connect(lambda *_: self._sync())
        self._bar.valueChanged.connect(lambda *_: self._sync())
        area.installEventFilter(self)
        self.hide()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt naming
        if event.type() == QEvent.Type.Resize:
            self._sync()
        return False

    def _track(self) -> int:
        return self.parentWidget().height() - 2 * self.MARGIN

    def _sync(self) -> None:
        span = self._bar.maximum() - self._bar.minimum()
        if span <= 0:
            self.hide()
            return
        page, track = max(1, self._bar.pageStep()), self._track()
        height = max(self.LEAST, round(track * page / (page + span)))
        top = self.MARGIN + round((track - height) * self._bar.value() / span)
        left = self.parentWidget().width() - self.WIDTH - 2
        self.setGeometry(left, top, self.WIDTH, height)
        self.show()
        self.raise_()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._drag = (event.globalPosition().y(), self._bar.value())
        self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._drag is None:
            return
        start, value = self._drag
        room = max(1, self._track() - self.height())
        span = self._bar.maximum() - self._bar.minimum()
        self._bar.setValue(round(value + (event.globalPosition().y() - start) * span / room))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._drag = None
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt naming
        QApplication.sendEvent(self._bar, event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        lit = self._drag is not None or self.underMouse()
        width = 6 if lit else 4
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 150 if lit else 80))
        rect = QRectF(self.width() - width - 2, 0, width, self.height())
        painter.drawRoundedRect(rect, width / 2, width / 2)
        painter.end()


def round_menu(menu: QMenu) -> None:
    """Let the menu's rounded corners show what is behind them, not a square."""
    menu.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
    menu.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint, True)
    menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
