# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Run one slow piece of work off the window's thread and wait for it with a small window."""

from __future__ import annotations

import threading
from collections.abc import Callable

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QDialog, QLabel, QProgressBar, QVBoxLayout, QWidget

#: Work that ends within this many seconds shows no window at all.
QUICK_SECONDS = 0.2
_POLL_MS = 50


class _WaitDialog(QDialog):
    """Stays until the work has ended: Escape and the close button do nothing."""

    def __init__(self, parent: QWidget | None, text: str, thread: threading.Thread) -> None:
        super().__init__(parent)
        self._thread = thread
        self.setWindowTitle(parent.windowTitle() if parent is not None else "Nadare")
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        label = QLabel(text)
        label.setWordWrap(True)
        layout.addWidget(label)
        bar = QProgressBar()
        bar.setRange(0, 0)
        layout.addWidget(bar)
        self.setMinimumWidth(320)
        self._timer = QTimer(self)
        self._timer.setInterval(_POLL_MS)
        self._timer.timeout.connect(self._check)
        self._timer.start()

    def _check(self) -> None:
        if not self._thread.is_alive():
            self._timer.stop()
            self.accept()

    def reject(self) -> None:
        if not self._thread.is_alive():
            super().reject()


def run[T](parent: QWidget | None, text: str, work: Callable[[], T]) -> T:
    """Run ``work`` on its own thread, show ``text`` meanwhile, and return its answer.

    What ``work`` raises is raised here. ``work`` must not touch any widget.
    """
    answer: list[T] = []
    failure: list[BaseException] = []

    def target() -> None:
        try:
            answer.append(work())
        except BaseException as exc:  # noqa: BLE001 - raised again in the window's thread
            failure.append(exc)

    thread = threading.Thread(target=target, name="nadare-waiting", daemon=True)
    thread.start()
    thread.join(QUICK_SECONDS)
    if thread.is_alive():
        dialog = _WaitDialog(parent, text, thread)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
        thread.join()
    if failure:
        raise failure[0]
    return answer[0]


__all__ = ["run"]
