# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The game page's known issues (#2093): one line under the status, the full text on a click.

The same notices the banner reads once per start, filtered to this game by
:func:`nadare.core.notices.for_kind`. Unlike the banner, a row cannot be dismissed: it stays
until the index drops the notice or the player updates past its ``below``. The section is
separate from NEWS, so it shows on games without a news feed and during an operation.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from PyQt6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ... import __version__
from ...core import notices
from ..controls import paint_chevron, tinted_pixmap
from ..i18n import tr
from ..theme import ACCENT_HI, scaled, set_state_property

#: Icon, text and icon colour, and fill of the line for each severity. The fills are nearly
#: solid, so the words read on any art.
_CHIP_LOOK = {
    "block": ("error", "#ffb4b4", QColor(52, 16, 20, 224)),
    "warn": ("warning", "#ffd591", QColor(46, 33, 12, 224)),
    "info": ("info", "#c9d1de", QColor(14, 19, 28, 200)),
}


def _badge(severity: str) -> tuple[str, str]:
    """(pill text, pill state) for a severity; translated each time it is shown."""
    if severity == "block":
        return tr("Broken"), "bad"
    if severity == "warn":
        return tr("Warning"), "warn"
    return tr("Info"), "info"


class IssueChip(QPushButton):
    """The known issues in one line: the text of the only one, or how many there are."""

    HEIGHT, PAD, ICON, CHEVRON = 34, 13, 17, 14

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("IssueChip")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.severity = "info"
        self.opened = False

    def _frame_width(self) -> int:
        return scaled(2 * self.PAD + self.ICON + self.CHEVRON + 18)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        self.ensurePolished()
        text = self.fontMetrics().horizontalAdvance(self.text()) + 2
        return QSize(min(text + self._frame_width(), scaled(620)), scaled(self.HEIGHT))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return QSize(min(self.sizeHint().width(), scaled(200)), scaled(self.HEIGHT))

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        icon_name, color, fill = _CHIP_LOOK.get(self.severity, _CHIP_LOOK["info"])
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        lit = self.underMouse() or self.opened
        painter.setPen(QPen(QColor(ACCENT_HI), 2) if self.hasFocus() else Qt.PenStyle.NoPen)
        painter.setBrush(fill.lighter(140) if lit else fill)
        painter.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        icon, pad = scaled(self.ICON), scaled(self.PAD)
        middle = self.height() / 2
        painter.drawPixmap(QPointF(pad, middle - icon / 2), tinted_pixmap(icon_name, icon, color))
        left = pad + icon + scaled(8)
        room = self.width() - self._frame_width() + 2
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, room)
        painter.setPen(QColor(color))
        painter.drawText(
            QRectF(left, 0, room + 2, self.height()), int(Qt.AlignmentFlag.AlignVCenter), text
        )
        chevron = scaled(self.CHEVRON)
        center = QPointF(self.width() - pad - chevron / 2 + 2, middle + 1)
        paint_chevron(painter, center, chevron, QColor(color))
        painter.end()


class KnownIssueRow(QFrame):
    """One notice: its text (plain, never markup), the fix and an optional link."""

    def __init__(self, item: notices.Notice, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.notice = item
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(scaled(12))
        text, state = _badge(item.severity)
        icon_name, color, _fill = _CHIP_LOOK.get(item.severity, _CHIP_LOOK["info"])
        self.badge = QLabel()
        self.badge.setPixmap(tinted_pixmap(icon_name, scaled(20), color))
        self.badge.setAccessibleName(text)
        self.badge.setToolTip(text)
        set_state_property(self.badge, state)
        layout.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)
        self.text_label = QLabel(item.text)
        self.text_label.setObjectName("IssueText")
        self.text_label.setTextFormat(Qt.TextFormat.PlainText)
        self.text_label.setWordWrap(True)
        self.text_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        # The release that fixes it, under the text (``fixed_in``).
        self.fixed_label = QLabel(
            tr("Fixed in Nadare v{version}", version=item.fixed_in) if item.fixed_in else ""
        )
        self.fixed_label.setObjectName("IssueFixed")
        self.fixed_label.setTextFormat(Qt.TextFormat.PlainText)
        self.fixed_label.setVisible(bool(item.fixed_in))
        text_column = QVBoxLayout()
        text_column.setContentsMargins(0, 0, 0, 0)
        text_column.setSpacing(scaled(10))
        text_column.addWidget(self.text_label)
        text_column.addWidget(self.fixed_label)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(scaled(8))
        # Shown once the update check has found a release that fixes it.
        self.update_button = QPushButton(tr("Update Nadare"))
        self.update_button.setObjectName("IssueUpdate")
        self.update_button.setVisible(False)
        buttons.addWidget(self.update_button)
        self.link_button = QPushButton(tr("Learn more"))
        self.link_button.setObjectName("IssueLink")
        self.link_button.setVisible(bool(item.link))
        buttons.addWidget(self.link_button)
        buttons.addStretch(1)
        text_column.addLayout(buttons)
        layout.addLayout(text_column, 1)


class IssuePopup(QFrame):
    """The full text of the known issues, on a card over the page beside its line."""

    WIDTH = 480

    def __init__(self, page: QWidget, chip: IssueChip) -> None:
        super().__init__(page)
        self.setObjectName("IssuePopup")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._chip = chip
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(*(scaled(n) for n in (18, 16, 18, 16)))
        self.rows.setSpacing(scaled(16))
        self.hide()

    def toggle(self) -> None:
        self.close_card() if self.isVisible() else self.open_card()

    def open_card(self) -> None:
        if not self.rows.count():
            return
        self.reposition()
        self.show()
        self.raise_()
        self.setFocus()
        self._chip.opened = True
        self._chip.update()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def close_card(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._chip.opened = False
        self._chip.update()
        self.hide()

    def reposition(self) -> None:
        """Above the line, or below it when there is more room there; always inside the page."""
        page = self.parentWidget()
        if page is None:
            return
        gap, edge = scaled(10), scaled(12)
        width = min(scaled(self.WIDTH), page.width() - 2 * edge)
        self.setFixedWidth(width)
        layout = self.layout()
        for row in self.findChildren(KnownIssueRow):
            # A wrapped label asks for a pixel or two less than its last line needs.
            inner = width - 2 * scaled(18) - scaled(20 + 12)
            # The height set last time counts as a minimum, so it is taken off before measuring.
            row.text_label.setMinimumHeight(0)
            row.text_label.setFixedHeight(row.text_label.heightForWidth(inner) + 4)
            row.layout().invalidate()
            row.updateGeometry()  # the card's layout remembers each row's old height
        layout.invalidate()
        layout.activate()
        needed = layout.heightForWidth(width) if layout.hasHeightForWidth() else 0
        height = max(needed, layout.sizeHint().height() if needed <= 0 else 0)
        place = self._chip.mapTo(page, QPoint(0, 0))
        above, below = place.y() - gap - edge, page.height() - place.y() - self._chip.height()
        up = above >= height or above >= below
        height = min(height, page.height() - 2 * edge)
        self.setFixedHeight(height)
        top = place.y() - gap - height if up else place.y() + self._chip.height() + gap
        left = min(max(edge, place.x()), page.width() - width - edge)
        self.move(left, min(max(edge, top), page.height() - height - edge))

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.key() == Qt.Key.Key_Escape:
            self.close_card()
            self._chip.setFocus()
            return
        super().keyPressEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt naming
        if event.type() == QEvent.Type.MouseButtonPress and isinstance(watched, QWidget):
            inside = watched is self or self.isAncestorOf(watched)
            if not inside and watched is not self._chip:
                self.close_card()
        return False


class KnownIssuesMixin:
    """Mixin for :class:`GameView`; see the module text."""

    def _build_known_issues(self) -> QFrame:
        self._known_issues: list[notices.Notice] = []
        self._update_offer: str | None = None
        self.known_issue_rows: list[KnownIssueRow] = []
        # The line on the page; the rows live on the card it opens.
        self.known_issues_frame = QFrame()
        self.known_issues_frame.setObjectName("IssueLine")
        line = QHBoxLayout(self.known_issues_frame)
        line.setContentsMargins(0, 0, 0, 0)
        self.issue_chip = IssueChip()
        line.addWidget(self.issue_chip)
        line.addStretch(1)
        self.issue_popup = IssuePopup(self, self.issue_chip)
        self.issue_chip.clicked.connect(self.issue_popup.toggle)
        self._known_issues_layout = self.issue_popup.rows
        self.known_issues_frame.setVisible(False)
        return self.known_issues_frame

    def set_known_issues(self, items: Iterable[notices.Notice] | None) -> None:
        """Keep the whole feed; each game page shows its own slice of it."""
        self._known_issues = list(items or [])
        self._render_known_issues()

    def set_update_offer(self, version: str | None) -> None:
        """The release the update check found (``None``: none, or updates are not Nadare's)."""
        self._update_offer = version or None
        for row in self.known_issue_rows:
            row.update_button.setVisible(notices.update_fixes(row.notice, self._update_offer))
        if self.issue_popup.isVisible():
            self.issue_popup.reposition()

    def _render_known_issues(self) -> None:
        if self.issue_popup.isVisible():
            self.issue_popup.close_card()
        for row in self.known_issue_rows:
            self._known_issues_layout.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.known_issue_rows = []
        profile: Any = getattr(self, "_profile_data", None) or {}
        kind = str(profile.get("backend") or "")
        for item in notices.for_kind(self._known_issues, __version__, kind):
            row = KnownIssueRow(item, self.issue_popup)
            link = item.link
            if link:
                # Opened through the page's opener, which only takes http(s) (as the banner).
                row.link_button.clicked.connect(lambda _=False, url=link: self._open_external(url))
            row.update_button.setVisible(notices.update_fixes(item, self._update_offer))
            row.update_button.clicked.connect(lambda _=False: self.update_requested.emit())
            self._known_issues_layout.addWidget(row)
            self.known_issue_rows.append(row)
        self.known_issues_frame.setVisible(bool(self.known_issue_rows))
        self._label_issue_chip()

    def _label_issue_chip(self) -> None:
        rows = self.known_issue_rows
        if not rows:
            return
        chip = self.issue_chip
        chip.severity = rows[0].notice.severity  # the feed is sorted, most severe first
        text = " ".join(rows[0].notice.text.split())
        if len(rows) > 1:
            text = tr("{count} known issues", count=len(rows))
        chip.setText(text)
        chip.setAccessibleName(tr("Known issues") + ": " + text)
        chip.setToolTip(tr("Show the full text"))
        chip.updateGeometry()
        chip.update()
