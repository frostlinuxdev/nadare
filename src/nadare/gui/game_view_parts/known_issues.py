# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The game page's known-issues list (#2093).

The same notices the banner reads once per start, filtered to this game by
:func:`nadare.core.notices.for_kind`. Unlike the banner, a row cannot be dismissed: it stays
until the index drops the notice or the player updates past its ``below``. The section is
separate from NEWS, so it shows on games without a news feed and during an operation.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ... import __version__
from ...core import notices
from ..i18n import tr
from ..theme import set_state_property


def _badge(severity: str) -> tuple[str, str]:
    """(pill text, pill state) for a severity; translated each time it is shown."""
    if severity == "block":
        return tr("Broken"), "bad"
    if severity == "warn":
        return tr("Warning"), "warn"
    return tr("Info"), "info"


class KnownIssueRow(QFrame):
    """One notice: a severity pill, its text (plain, never markup) and an optional link."""

    def __init__(self, item: notices.Notice, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.notice = item
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        text, state = _badge(item.severity)
        self.badge = QLabel(text)
        self.badge.setObjectName("Pill")
        set_state_property(self.badge, state)
        layout.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)
        self.text_label = QLabel(item.text)
        self.text_label.setTextFormat(Qt.TextFormat.PlainText)
        self.text_label.setWordWrap(True)
        # The release that fixes it, under the text (``fixed_in``).
        self.fixed_label = QLabel(
            tr("Fixed in Nadare v{version}", version=item.fixed_in) if item.fixed_in else ""
        )
        self.fixed_label.setObjectName("Muted")
        self.fixed_label.setTextFormat(Qt.TextFormat.PlainText)
        self.fixed_label.setVisible(bool(item.fixed_in))
        text_column = QVBoxLayout()
        text_column.setContentsMargins(0, 0, 0, 0)
        text_column.setSpacing(2)
        text_column.addWidget(self.text_label)
        text_column.addWidget(self.fixed_label)
        layout.addLayout(text_column, 1)
        # Shown once the update check has found a release that fixes it.
        self.update_button = QPushButton(tr("Update Nadare"))
        self.update_button.setVisible(False)
        layout.addWidget(self.update_button, 0, Qt.AlignmentFlag.AlignTop)
        self.link_button = QPushButton(tr("Learn more"))
        self.link_button.setObjectName("GhostButton")
        self.link_button.setVisible(bool(item.link))
        layout.addWidget(self.link_button, 0, Qt.AlignmentFlag.AlignTop)


class KnownIssuesMixin:
    """Mixin for :class:`GameView`; see the module text."""

    def _build_known_issues(self) -> QFrame:
        self._known_issues: list[notices.Notice] = []
        self._update_offer: str | None = None
        self.known_issue_rows: list[KnownIssueRow] = []
        self.known_issues_frame = QFrame()
        self.known_issues_frame.setObjectName("NewsSection")
        layout = QVBoxLayout(self.known_issues_frame)
        layout.setContentsMargins(16, 12, 16, 14)
        layout.setSpacing(6)
        title = QLabel(tr("KNOWN ISSUES"))
        title.setObjectName("Section")
        layout.addWidget(title)
        self._known_issues_layout = layout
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

    def _render_known_issues(self) -> None:
        for row in self.known_issue_rows:
            self._known_issues_layout.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.known_issue_rows = []
        profile: Any = getattr(self, "_profile_data", None) or {}
        kind = str(profile.get("backend") or "")
        for item in notices.for_kind(self._known_issues, __version__, kind):
            row = KnownIssueRow(item, self.known_issues_frame)
            link = item.link
            if link:
                # Opened through the page's opener, which only takes http(s) (as the banner).
                row.link_button.clicked.connect(lambda _=False, url=link: self._open_external(url))
            row.update_button.setVisible(notices.update_fixes(item, self._update_offer))
            row.update_button.clicked.connect(lambda _=False: self.update_requested.emit())
            self._known_issues_layout.addWidget(row)
            self.known_issue_rows.append(row)
        self.known_issues_frame.setVisible(bool(self.known_issue_rows))
