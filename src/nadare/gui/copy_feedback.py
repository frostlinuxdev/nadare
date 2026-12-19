# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Transient "Copied" feedback for clipboard buttons (#2503)."""

from __future__ import annotations

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QAbstractButton

from . import i18n

#: Duration in milliseconds that a Copy button displays "Copied" before restoring its label.
COPIED_MS = 2000


def flash_copied(button: QAbstractButton, ms: int = COPIED_MS) -> QTimer:
    """Show ``Copied`` on ``button`` for ``ms`` ms, then restore its old label (#2503).

    Clicking again before the timer finishes restarts the countdown without losing
    the original text. The timer is parented to ``button`` so closing the dialog
    stops and deletes it cleanly.
    """
    timer: QTimer | None = getattr(button, "_copied_timer", None)
    if timer is None:
        timer = QTimer(button)
        timer.setSingleShot(True)

        def _restore() -> None:
            original = getattr(button, "_copied_restore_text", None)
            if original is not None:
                button._copied_restore_text = None  # type: ignore[attr-defined]
                button.setText(original)

        timer.timeout.connect(_restore)
        button._copied_timer = timer  # type: ignore[attr-defined]
    if getattr(button, "_copied_restore_text", None) is None:
        button._copied_restore_text = button.text()  # type: ignore[attr-defined]
    button.setText(i18n.tr("Copied"))
    timer.start(ms)
    return timer


__all__ = ["COPIED_MS", "flash_copied"]
