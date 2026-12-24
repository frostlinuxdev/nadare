# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The sidebar at the left of the window, its brand and buttons, and the short messages (toast).

It has two widths: with the names of the games, or their icons alone. Each part has ``wide`` and
``set_wide``, and the main window changes them together.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from PyQt6.QtCore import QPoint, QRect, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .controls import tinted_pixmap
from .i18n import tr
from .theme import ACCENT, ACCENT_HI, ACCENT_INK, BAD, BG, brand_pixmap, repolish, scaled

#: Design width of the rail with icons alone, and with names (px, before the layout scale).
RAIL_WIDTH, WIDE_WIDTH = 80, 216
#: The narrowest window with names: the game page needs 800 beside the rail.
WIDE_FROM = 800 + WIDE_WIDTH
#: Laid over the art, and the plain rail when the page has none.
_OVER_ART, _PLAIN = QColor(7, 11, 18, 184), QColor(BG)
#: An open page or game: its fill, and the thin line around it.
OPEN_FILL, OPEN_LINE = QColor(61, 139, 253, 40), QColor(110, 168, 255, 120)


def show_name(widget: QWidget, text: str) -> None:
    """Say what an icon is at once, to its right: icons alone have to be guessed."""
    if text:
        place = widget.mapToGlobal(QPoint(widget.width() + 2, widget.height() // 2 - 24))
        QToolTip.showText(place, text, widget)


class Rail(QWidget):
    """The rail. ``art`` paints the open game's picture behind it and says if it did."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Sidebar")
        self.art: Callable[[QPainter], bool] | None = None
        self.set_wide(False)

    def set_wide(self, wide: bool) -> None:
        self.wide = wide
        self.setFixedWidth(scaled(WIDE_WIDTH if wide else RAIL_WIDTH))

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.fillRect(self.rect(), _PLAIN)
        if self.art is not None and self.art(painter):
            painter.fillRect(self.rect(), _OVER_ART)
        else:
            painter.fillRect(self.width() - 1, 0, 1, self.height(), QColor(110, 168, 255, 36))
        painter.end()


class SidebarToggle(QPushButton):
    """Shows or hides the games' names. On the narrow rail it lies on the mark, unseen until the
    pointer or the keyboard is on it."""

    SIZE, ICON = 30, 19

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._ring = False
        self.set_wide(False)

    def focusInEvent(self, event) -> None:  # noqa: N802 - Qt naming
        # The window hands its first button the focus when it opens: the mark stays then.
        self._ring = event.reason() != Qt.FocusReason.ActiveWindowFocusReason
        super().focusInEvent(event)

    def set_wide(self, wide: bool) -> None:
        self.wide = wide
        says = tr("Show icons only") if wide else tr("Show the games' names")
        self.setToolTip(says)
        self.setAccessibleName(says)
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().enterEvent(event)
        show_name(self, self.toolTip())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        lit = self.underMouse() or self.isDown() or (self.hasFocus() and self._ring)
        if not (lit or self.wide):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if lit:
            painter.setPen(OPEN_LINE)
            painter.setBrush(QColor(110, 168, 255, 26) if self.wide else QColor(BG))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 9, 9)
        icon = scaled(self.ICON if self.wide else RailButton.ICON)
        color = "#ffffff" if lit else "#a9b8d6"
        at = QPoint((self.width() - icon) // 2, (self.height() - icon) // 2)
        painter.drawPixmap(at, tinted_pixmap("sidebar", icon, color))
        painter.end()


class BrandWords(QWidget):
    """NADARE, with 雪崩 and BETA under it."""

    def __init__(self) -> None:
        super().__init__()
        self.word = QLabel("NADARE")
        self.word.setObjectName("Wordmark")
        self.cjk = QLabel("雪崩")
        self.cjk.setObjectName("BrandCJK")
        self.beta = QLabel("BETA")
        self.beta.setObjectName("RailBeta")
        words = QVBoxLayout(self)
        words.setContentsMargins(0, 0, 0, 0)
        words.setSpacing(scaled(3))
        words.addWidget(self.word)
        under = QHBoxLayout()
        under.setSpacing(scaled(8))
        under.addWidget(self.cjk)
        under.addWidget(self.beta)
        under.addStretch(1)
        words.addLayout(under)


class Brand(QWidget):
    """The mark with the name and BETA beside it, or the mark alone on the narrow rail."""

    def __init__(self, about: str) -> None:
        super().__init__()
        self.mark = QFrame()
        self.mark.setObjectName("BrandMark")
        self.mark.setFixedSize(scaled(40), scaled(40))
        self.mark.setAccessibleName(about)
        self.icon = QLabel()
        self.icon.setObjectName("BrandGlyph")
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon.setPixmap(brand_pixmap(scaled(26)))
        inside = QVBoxLayout(self.mark)
        inside.setContentsMargins(0, 0, 0, 0)
        inside.addWidget(self.icon)
        self.words = BrandWords()
        self.word, self.cjk, self.beta = self.words.word, self.words.cjk, self.words.beta
        for part in (self.mark, self.word, self.cjk, self.beta):
            part.setToolTip(about)
        self._row = QHBoxLayout(self)
        self._row.setSpacing(scaled(12))
        self._row.addWidget(self.mark, 0, Qt.AlignmentFlag.AlignCenter)
        self._row.addWidget(self.words, 1)
        self.toggle = SidebarToggle(self)
        self.set_wide(False)

    def set_wide(self, wide: bool) -> None:
        self.wide = wide
        self.words.setVisible(wide)
        self._row.setContentsMargins(scaled(16) if wide else 0, 0, scaled(8) if wide else 0, 0)
        self.toggle.set_wide(wide)
        self._place_toggle()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._place_toggle()

    def _place_toggle(self) -> None:
        """At the right of the name, or on the mark."""
        mark = self.mark.width()
        if self.wide:
            side = scaled(SidebarToggle.SIZE)
            place = QRect(self.width() - side - scaled(8), (self.height() - side) // 2, side, side)
        else:
            place = QRect((self.width() - mark) // 2, (self.height() - mark) // 2, mark, mark)
        self.toggle.setGeometry(place)
        self.toggle.raise_()


class RailButton(QPushButton):
    """A page of the launcher as an icon. ``text()`` is its name, as on a normal button."""

    SIZE, ICON = QSize(72, 42), 24
    WIDE_SIZE, WIDE_ICON, WIDE_LABEL = QSize(196, 38), 20, 13

    def __init__(self, text: str, icon: str, *, accent: bool = False) -> None:
        super().__init__(text)
        self._icon_name, self._accent, self._ring = icon, accent, False
        self.setObjectName("NavItem")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.set_wide(False)

    def set_wide(self, wide: bool) -> None:
        self.wide = wide
        size = self.WIDE_SIZE if wide else self.SIZE
        self.setFixedSize(scaled(size.width()), scaled(size.height()))
        self.update()

    def count(self) -> str:
        """The number in ``Downloads (3)``, shown as a small badge."""
        found = re.search(r"\((\d+)\)", self.text())
        return found.group(1) if found else ""

    def name(self) -> str:
        """The page's name without the number."""
        return re.sub(r"\s*\(\d+\)", "", self.text())

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().enterEvent(event)
        if not self.wide or self.toolTip():  # a wide one has its name beside the icon
            show_name(self, self.toolTip() or self.text())

    def focusInEvent(self, event) -> None:  # noqa: N802 - Qt naming
        # The window hands its first button the focus when it opens: no ring for that.
        self._ring = event.reason() != Qt.FocusReason.ActiveWindowFocusReason or self._ring
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.reason() != Qt.FocusReason.ActiveWindowFocusReason:
            self._ring = False
        super().focusOutEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        active = self.property("active") == "true"
        lit = self.underMouse() or self.isDown()
        if self.wide:
            self._paint_wide(painter, active, lit)
            painter.end()
            return
        icon = scaled(self.ICON)
        # A round-ended marker behind the icon.
        tall = icon + scaled(14)
        rect = QRectF((self.width() - scaled(56)) / 2, (self.height() - tall) / 2, scaled(56), tall)
        painter.setPen(Qt.PenStyle.NoPen)
        if self._accent:
            fill, color = QColor(ACCENT_HI if lit else ACCENT), ACCENT_INK
        elif active:
            fill, color = OPEN_FILL, "#dbe8ff"
        else:
            fill, color = QColor(255, 255, 255, 22 if lit else 0), "#ffffff" if lit else "#a9b8d6"
        painter.setBrush(fill)
        if active and not self._accent:
            painter.setPen(OPEN_LINE)
        painter.drawRoundedRect(rect, tall / 2, tall / 2)
        if self.hasFocus() and self._ring:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            pen = painter.pen()
            pen.setStyle(Qt.PenStyle.SolidLine)
            pen.setColor(QColor(ACCENT_HI))
            pen.setWidth(2)
            painter.setPen(pen)
            painter.drawRoundedRect(rect, tall / 2, tall / 2)
        painter.drawPixmap(
            (self.width() - icon) // 2,
            (self.height() - icon) // 2,
            tinted_pixmap(self._icon_name, icon, color),
        )
        count = self.count()
        if count:
            self._paint_count(painter, count)
        painter.end()

    def _paint_wide(self, painter: QPainter, active: bool, lit: bool) -> None:
        """The icon with the name beside it."""
        icon = scaled(self.WIDE_ICON)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        painter.setPen(Qt.PenStyle.NoPen)
        if self._accent:
            fill, color = QColor(ACCENT_HI if lit else ACCENT), ACCENT_INK
        elif active:
            fill, color = OPEN_FILL, "#9cc2ff"
            painter.setPen(OPEN_LINE)
        else:
            fill, color = QColor(110, 168, 255, 26 if lit else 0), "#ffffff" if lit else "#a9b8d6"
        if self.hasFocus() and self._ring:
            painter.setPen(QPen(QColor(ACCENT_HI), 2))
        painter.setBrush(fill)
        painter.drawRoundedRect(rect, 9, 9)
        painter.drawPixmap(
            scaled(12), (self.height() - icon) // 2, tinted_pixmap(self._icon_name, icon, color)
        )
        count = self.count()
        font = QFont(self.font())
        font.setPixelSize(scaled(self.WIDE_LABEL))
        font.setWeight(QFont.Weight.DemiBold if active or self._accent else QFont.Weight.Medium)
        painter.setFont(font)
        painter.setPen(QColor(color))
        place = self.rect().adjusted(scaled(44), 0, -scaled(34 if count else 8), 0)
        painter.drawText(
            place,
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            painter.fontMetrics().elidedText(
                self.name(), Qt.TextElideMode.ElideRight, place.width()
            ),
        )
        if count:
            self._paint_count(painter, count)

    def _paint_count(self, painter: QPainter, count: str) -> None:
        font = QFont(self.font())
        font.setPixelSize(scaled(11))
        font.setBold(True)
        painter.setFont(font)
        side = scaled(17)
        width = max(side, painter.fontMetrics().horizontalAdvance(count) + scaled(9))
        place = QRect(self.width() - width - 2, 2, width, side)
        if self.wide:
            place.moveTo(self.width() - width - scaled(10), (self.height() - side) // 2)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT))
        painter.drawRoundedRect(place, side / 2, side / 2)
        painter.setPen(QColor(ACCENT_INK))
        painter.drawText(place, int(Qt.AlignmentFlag.AlignCenter), count)


class Toast(QFrame):
    """A message at the top of the page that goes away by itself. A click closes it."""

    SHOWN_MS, WIDTH, TOP, SIGN = 6000, 560, 18, 20

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # Its own label: the status line moves on while an error is still open here.
        self.label = QLabel()
        self.label.setObjectName("ToastText")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        row = QHBoxLayout(self)
        row.setContentsMargins(*(scaled(n) for n in (16, 12, 18, 12)))
        row.setSpacing(scaled(12))
        self._sign = QLabel()
        self._sign.setFixedWidth(scaled(self.SIGN))
        row.addWidget(self._sign)
        row.addWidget(self.label)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def _show_as(self, error: bool) -> None:
        name, color = ("error", BAD) if error else ("info", ACCENT)
        self._sign.setPixmap(tinted_pixmap(name, scaled(self.SIGN), color))
        self.setProperty("error", error)
        repolish(self)

    def hold(self) -> None:
        """Mark the message as an error and keep it until it is clicked or replaced."""
        self._timer.stop()
        self._show_as(True)
        self.reposition()

    def pop(self, text: str) -> None:
        self.label.setText(text)
        self.label.setToolTip(text)
        self._show_as(False)
        self.reposition()
        self.show()
        self.raise_()
        self._timer.start(self.SHOWN_MS)

    def reposition(self) -> None:
        page = self.parentWidget()
        if page is None:
            return
        most = min(scaled(self.WIDTH), page.width() - 2 * scaled(self.TOP))
        pad = scaled(16 + self.SIGN + 12 + 18) + 2
        text = self.label.fontMetrics().horizontalAdvance(self.label.text()) + pad + 4
        width = max(scaled(120), min(most, text))
        self.setFixedSize(width, max(self.layout().heightForWidth(width), scaled(40)))
        self.move((page.width() - width) // 2, scaled(self.TOP))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self.hide()
        event.accept()
