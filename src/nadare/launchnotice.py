# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Say why a game did not start when ``nadare launch`` ran from a shortcut (#1876).

A menu, desktop or Steam shortcut runs ``nadare launch -p <game>`` with ``Terminal=false``, so
a game that is not installed, needs an update or is on hold did nothing at all when clicked:
the reason went to a stderr nobody reads. With no terminal it now also shows a notification.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from typing import Any, Protocol

from .core import i18n, steamdeck

log = logging.getLogger(__name__)

#: How long the Game Mode refusal window stays open before closing itself (#2113).
DIALOG_TIMEOUT_MS = 30_000


class _HasProfiles(Protocol):
    profiles: Mapping[str, Mapping[str, Any]]


def has_terminal() -> bool:
    """Whether someone can read stderr: false for a menu, desktop or Steam shortcut."""
    try:
        return bool(sys.stderr is not None and sys.stderr.isatty())
    except (OSError, ValueError):
        return False


def in_game_mode(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this launch runs inside Steam's Game Mode (gamescope session)."""
    return steamdeck.in_game_mode(environ)


def has_display(environ: Mapping[str, str] | None = None) -> bool:
    """Whether Qt has a display (or explicit platform plugin) to open a window on."""
    env = os.environ if environ is None else environ
    return bool(
        env.get("QT_QPA_PLATFORM", "").strip()
        or env.get("DISPLAY", "").strip()
        or env.get("WAYLAND_DISPLAY", "").strip()
    )


def show_dialog(title: str, body: str, *, timeout_ms: int = DIALOG_TIMEOUT_MS) -> bool:
    """Show a short-lived OK window for Steam Game Mode, where notifications do not appear."""
    if not has_display():
        return False
    try:
        from PyQt6.QtCore import Qt, QTimer
        from PyQt6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(body)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.setDefaultButton(QMessageBox.StandardButton.Ok)
        timer = QTimer(box)
        timer.setSingleShot(True)
        timer.timeout.connect(box.accept)
        timer.start(max(1, int(timeout_ms)))
        try:
            box.exec()
        finally:
            timer.stop()
        return True
    except Exception:  # noqa: BLE001 - a missing Qt or display must never change the exit code
        log.debug("could not show the launch refusal window", exc_info=True)
        return False


def refused(config: _HasProfiles, name: str, message: str) -> None:
    """Notify that ``name`` did not start and why, unless a terminal shows the error already."""
    if has_terminal():
        return
    data = config.profiles.get(name) if name else None
    title = str((data or {}).get("title") or name or "The game")
    summary = i18n.translate("{title} did not start", title=title)
    body = f"{message}\n" + i18n.translate("Open Nadare for details.")
    try:
        from .gui import notify

        notify.send(summary, body)
    except Exception:  # noqa: BLE001 - a missing Qt or bus must never change the exit code
        log.debug("could not send the launch notification", exc_info=True)
    if in_game_mode():
        try:
            show_dialog(summary, body)
        except Exception:  # noqa: BLE001 - a missing Qt or display must never change the exit code
            log.debug("could not show the launch refusal window", exc_info=True)


def refused_launch(
    command: str, config: _HasProfiles | None, name: str | None, message: str | None
) -> None:
    """:func:`refused` for ``nadare launch`` only; no ``message`` or another command: nothing.

    ``config`` is None when the settings could not be read: the game is named by its key.
    """
    if command == "launch" and message:
        refused(config or _NoProfiles(), name or "", message)


def notice_not_accepted(command: str, config: _HasProfiles, name: str | None, notice: str) -> None:
    """Print the account notice and how to accept it; a shortcut, with no terminal, notifies."""
    print(notice)
    print(
        i18n.translate("rerun with --accept-account-notice to accept the account notice"),
        file=sys.stderr,
    )
    message = i18n.translate("Open Nadare and accept the account notice first.")
    refused_launch(command, config, name, message)


def cli_error(args: Any, message: str, code: int) -> int:
    """Print ``[error] message`` to stderr, notify a shortcut launch, and return ``code``.

    For failures before the settings are read (#2113): the game is named by its key.
    """
    print(f"[error] {message}", file=sys.stderr)
    refused_launch(getattr(args, "command", ""), None, getattr(args, "profile", None), message)
    return code


class _NoProfiles:
    profiles: Mapping[str, Mapping[str, Any]] = {}
