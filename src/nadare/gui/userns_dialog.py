# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A friendly dialog for Ubuntu's AppArmor user-namespace block (#429).

The raw fix is a wall of shell text. This dialog explains the problem in two
plain sentences, offers Ubuntu's normal password prompt through ``pkexec``, and
keeps the shell text behind "Show details" for anyone who prefers a terminal.
"""

from __future__ import annotations

import threading

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core import userns
from .dialog_layout import fit_dialog, make_scroll_body

_COPIED = "Copied. Paste it into a terminal, then try again."
_WAITING = "Waiting for your password…"

#: What runs the blocked operation again once the permission is given (#1338: the block is now
#: caught before Play, so the dialog itself can start the game).
_RETRY_LABELS = {"launch": "Play now", "install": "Install now", "update": "Update now"}
_RETRY_DEFAULT = "Try again"
_DONE_NO_RETRY = "Done. Try again now."


class UsernsDialog(QDialog):
    """Explain the AppArmor block and offer a one-click fix."""

    fixed = pyqtSignal(bool, str)  # ok, message from the background fix

    def __init__(
        self, message: str, parent: QWidget | None = None, *, retry_op: str | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Permission needed")
        self.setMinimumWidth(560)
        self._shown_once = False
        self._message = message
        self._retry_op = retry_op
        #: True when the player pressed the retry button after a successful fix.
        self.retry_requested = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)

        heading = QLabel(self.windowTitle())
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        layout.addWidget(heading)

        self._scroll, _body, body_layout = make_scroll_body(spacing=12)

        summary = (userns.RUNTIME_MOVED_MESSAGE if userns.RUNTIME_MOVED_MESSAGE in message
                   else userns.SHORT_MESSAGE + "\n\n" + userns.WITHOUT_IT)
        self.summary = QLabel(summary)
        self.summary.setWordWrap(True)
        body_layout.addWidget(self.summary)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        body_layout.addWidget(self.status)

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setFont(QFont("monospace"))
        self.details.setMinimumHeight(180)
        head, _details = userns.split_hint(message)
        self.details.setPlainText((f"{head}\n\n" if head else "") + userns.hint())
        self.details.hide()
        body_layout.addWidget(self.details)
        layout.addWidget(self._scroll, 1)

        footer = QHBoxLayout()
        self.details_button = QPushButton("Show details")
        self.details_button.setObjectName("GhostButton")
        self.details_button.clicked.connect(self._toggle_details)
        footer.addWidget(self.details_button)
        footer.addStretch(1)

        self.copy_button = QPushButton("Copy fix command")
        self.copy_button.setObjectName("GhostButton")
        self.copy_button.clicked.connect(self._copy_command)
        footer.addWidget(self.copy_button)

        self.close_button = QPushButton("Close")
        self.close_button.setObjectName("GhostButton")
        self.close_button.clicked.connect(self.accept)
        footer.addWidget(self.close_button)

        self.fix_button = QPushButton("Fix it")
        self.fix_button.setObjectName("Primary")
        self.fix_button.setDefault(True)
        self.fix_button.clicked.connect(self._start_fix)
        self.fix_button.setVisible(userns.can_fix())
        footer.addWidget(self.fix_button)

        self.retry_button = QPushButton(_RETRY_LABELS.get(retry_op or "", _RETRY_DEFAULT))
        self.retry_button.setObjectName("Primary")
        self.retry_button.clicked.connect(self._retry)
        self.retry_button.hide()
        footer.addWidget(self.retry_button)

        layout.addLayout(footer)
        self._fit_height()

        self.fixed.connect(self._on_fixed)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().showEvent(event)
        self._fit_height(keep_width=self._shown_once)
        self._shown_once = True

    def _fit_height(self, *, keep_width: bool = False) -> None:
        fit_dialog(self, min_width=560, scroll=self._scroll, keep_width=keep_width)

    def _toggle_details(self) -> None:
        visible = self.details.isHidden()
        self.details.setVisible(visible)
        self.details_button.setText("Hide details" if visible else "Show details")
        self._fit_height(keep_width=self._shown_once)

    def _copy_command(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(userns.install_command())
        self.status.setText(_COPIED)

    def _start_fix(self) -> None:
        self.fix_button.setEnabled(False)
        self.status.setText(_WAITING)
        # The thread gets only a plain list, never the dialog: if it held the last reference,
        # the widget would be destroyed off the GUI thread (a segfault). A timer owned by the
        # dialog picks the answer up on the GUI thread and dies with the dialog.
        answer: list[tuple[bool, str]] = []
        threading.Thread(target=_run_fix, args=(answer,), daemon=True).start()
        timer = QTimer(self)
        timer.setInterval(50)
        timer.timeout.connect(lambda: self._collect_fix(answer, timer))
        timer.start()

    def _collect_fix(self, answer: list[tuple[bool, str]], timer: QTimer) -> None:
        if not answer:
            return
        timer.stop()
        timer.deleteLater()
        self.fixed.emit(*answer[0])

    def _on_fixed(self, ok: bool, message: str) -> None:
        if not ok:
            self.status.setText(message)
            self.fix_button.setEnabled(True)
            return
        self.fix_button.hide()
        self.copy_button.hide()
        if self._retry_op:
            self.status.setText(message)
            self.retry_button.show()
            self.retry_button.setDefault(True)
            self.retry_button.setFocus()
        else:
            self.status.setText(_DONE_NO_RETRY)

    def _retry(self) -> None:
        self.retry_requested = True
        self.accept()


__all__ = ["UsernsDialog"]


def _run_fix(answer: list[tuple[bool, str]]) -> None:
    """The password prompt, off the GUI thread. Touches no Qt object."""
    try:
        answer.append(userns.install_profile())
    except Exception:  # noqa: BLE001 - a background thread must never escape
        answer.append(
            (False, "Could not start the password prompt. Use Copy fix command instead.")
        )
