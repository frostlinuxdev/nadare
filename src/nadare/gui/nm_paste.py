# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Netmarble sign-in paste box (Mongil: Star Dive).

The sign-in runs in the user's browser and ends on a Netmarble page. The user copies that
page's address and pastes it here; the running login checks it and signs in.
"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices, QGuiApplication
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import i18n

#: Takes the pasted text; returns ``None`` when it was accepted, else what to tell the user.
Submit = Callable[[str], "str | None"]


class NetmarblePasteDialog(QDialog):
    """Show the sign-in link and take the address the browser ends on."""

    def __init__(self, url: str, submit: Submit, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._submit_fn = submit
        self.setWindowTitle(i18n.tr("Sign in to Netmarble"))
        self.setMinimumWidth(600)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(14)

        heading = QLabel(self.windowTitle())
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        root.addWidget(heading)

        intro = QLabel(
            i18n.tr(
                "Sign in on the Netmarble page in your browser. You end on a page with "
                "the Netmarble logo: copy that page's whole address (Ctrl+L, then Ctrl+C) "
                "and paste it below."
            )
        )
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        root.addWidget(intro)

        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.url_field = QLineEdit(url)
        self.url_field.setReadOnly(True)
        self.url_field.setCursorPosition(0)
        self.url_field.setAccessibleName("Netmarble sign-in address")
        url_row.addWidget(self.url_field, 1)
        self.open_button = QPushButton(i18n.tr("Open in browser"))
        self.open_button.setObjectName("GhostButton")
        self.open_button.clicked.connect(self._open_in_browser)
        url_row.addWidget(self.open_button)
        self.copy_button = QPushButton(i18n.tr("Copy"))
        self.copy_button.setObjectName("GhostButton")
        self.copy_button.clicked.connect(self._copy_url)
        url_row.addWidget(self.copy_button)
        root.addLayout(url_row)

        kicker = QLabel(i18n.tr("ADDRESS FROM YOUR BROWSER"))
        kicker.setObjectName("Section")
        root.addWidget(kicker)
        paste_row = QHBoxLayout()
        paste_row.setSpacing(8)
        self.paste = QLineEdit()
        self.paste.setPlaceholderText(i18n.tr("https://sgimage.netmarble.com/…"))
        self.paste.setAccessibleName("Pasted Netmarble address")
        # Return reaches the default "Sign in" button; connecting returnPressed as well
        # would submit twice.
        paste_row.addWidget(self.paste, 1)
        self.paste_button = QPushButton(i18n.tr("Paste"))
        self.paste_button.setObjectName("GhostButton")
        self.paste_button.setToolTip(i18n.tr("Use the address on the clipboard"))
        self.paste_button.clicked.connect(self._paste_clipboard)
        paste_row.addWidget(self.paste_button)
        root.addLayout(paste_row)

        self.error = QLabel("")
        self.error.setObjectName("StateBad")
        self.error.setWordWrap(True)
        self.error.hide()
        root.addWidget(self.error)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        footer.addStretch(1)
        self.cancel_button = QPushButton(i18n.tr("Cancel"))
        self.cancel_button.setObjectName("GhostButton")
        self.cancel_button.clicked.connect(self.reject)
        footer.addWidget(self.cancel_button)
        self.submit = QPushButton(i18n.tr("Sign in"))
        self.submit.setObjectName("Primary")
        self.submit.setDefault(True)
        self.submit.clicked.connect(self._submit)
        footer.addWidget(self.submit)
        root.addLayout(footer)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().showEvent(event)
        self.paste.setFocus()

    def done(self, result: int) -> None:
        self.paste.clear()  # the pasted address holds the sign-in; do not keep it around
        super().done(result)

    def _show_error(self, message: str) -> None:
        self.error.setText(message)
        self.error.show()

    def _submit(self) -> None:
        text = self.paste.text().strip()
        if not text:
            self._show_error(i18n.tr("Paste the address from your browser first."))
            self.paste.setFocus()
            return
        problem = self._submit_fn(text)
        if problem:
            self._show_error(str(problem))
            self.paste.selectAll()
            self.paste.setFocus()
            return
        self.error.hide()
        self.accept()

    def _paste_clipboard(self) -> None:
        self.paste.setText(QGuiApplication.clipboard().text().strip())
        self.error.hide()
        self.submit.setFocus()

    def _open_in_browser(self) -> None:
        url = self.url_field.text().strip()
        if url.startswith("https://"):
            QDesktopServices.openUrl(QUrl(url))

    def _copy_url(self) -> None:
        QGuiApplication.clipboard().setText(self.url_field.text().strip())
