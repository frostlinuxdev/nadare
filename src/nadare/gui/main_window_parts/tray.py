# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The system tray icon (#2256): show the window, Stop a running game, Quit.

Only where the desktop has a tray (a StatusNotifierItem host: KDE, Cinnamon, XFCE, GNOME with
the AppIndicator extension). Without one (plain GNOME, gamescope) nothing here runs and closing
the window works as before (#114, #1160).
"""

from __future__ import annotations

import hashlib

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from ...core import gamefacts, paths
from .. import i18n
from ..theme import app_icon, monochrome_icon

#: Config key: closing the window hides Nadare in the tray instead of quitting.
KEEP_IN_TRAY_KEY = "keep_in_tray"
#: Config key: the tray icon choice: ``colour`` (default), ``light`` or ``dark``.
TRAY_ICON_KEY = "tray_icon"
#: How often the tooltip is brought up to date with the running games.
TOOLTIP_REFRESH_MS = 3000


def tray_icon_choice(value: object) -> str:
    """The stored tray icon choice; missing or unknown means ``colour``."""
    return value if value in ("light", "dark") else "colour"


def tray_available() -> bool:
    """True when the desktop shows tray icons."""
    try:
        return bool(QSystemTrayIcon.isSystemTrayAvailable())
    except Exception:  # noqa: BLE001 - no tray is the safe answer
        return False


def tooltip_text(titles: list[str]) -> str:
    """``Nadare``, or which games are running."""
    if not titles:
        return "Nadare"
    if len(titles) == 1:
        return i18n.tr("Nadare: {game} is running").format(game=titles[0])
    games = ", ".join(titles[:-1]) + f" and {titles[-1]}"
    return i18n.tr("Nadare: {games} are running").format(games=games)


class TrayMixin:
    """Mixin for :class:`MainWindow`; see the module text."""

    _tray = None
    _tray_menu = None
    #: Set by the tray's Quit and a restart: this close really quits, whatever the setting says.
    _tray_quitting = False

    def _init_tray(self) -> None:
        if not tray_available():
            self._tray = None
            return
        self._tray_menu = QMenu(self)
        self._tray_menu.aboutToShow.connect(self._refresh_tray)
        icon = QSystemTrayIcon(self)
        icon.setIcon(self._current_tray_icon())
        icon.setContextMenu(self._tray_menu)
        icon.activated.connect(self._on_tray_activated)
        self._tray = icon
        self._refresh_tray()
        icon.show()
        self._tray_timer = QTimer(self)
        self._tray_timer.setInterval(TOOLTIP_REFRESH_MS)
        self._tray_timer.timeout.connect(self._refresh_tray_tooltip)
        self._tray_timer.start()

    def _current_tray_icon(self):
        """The tray icon for the saved choice; the window icon always stays in colour."""
        choice = tray_icon_choice(self.config.data.get(TRAY_ICON_KEY))
        if choice in ("light", "dark"):
            return monochrome_icon(choice)
        return app_icon()

    def _refresh_tray_icon(self) -> None:
        """Apply a changed tray icon setting to the running tray icon."""
        if self._tray is not None:
            self._tray.setIcon(self._current_tray_icon())

    def _version_seen(self, profile: str, version: str, action: str, *, mark=False) -> bool:
        """Keep acknowledgement across restarts without storing game names or versions."""
        kind = self.config.profiles[profile].get("backend")
        key = hashlib.sha256(repr((profile, kind, version, action)).encode()).hexdigest()
        path = paths.state_dir() / "game-updates" / key
        try:
            if mark:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch(exist_ok=False)
            else:
                return path.is_file()
        except FileExistsError:
            return True
        except OSError:
            return True
        return False

    def _notify_game_update(self, profile, status) -> None:
        version = status.data.get("latest_version")
        if (self._keeps_in_tray() and self.config.data.get("check_updates", True)
                and version and gamefacts.update_available(status)
                and not self._version_seen(profile, version, "notice", mark=True)):
            self._tray.showMessage(
                "Nadare", i18n.tr("{game} has an update", game=self._game_title(profile))
            )

    def _keeps_in_tray(self) -> bool:
        """Closing the window should only hide it (the setting is on and there is a tray)."""
        return (
            self._tray is not None
            and not self._tray_quitting
            and not self._close_requested_by_signal
            and bool(self.config.data.get(KEEP_IN_TRAY_KEY, False))
        )

    def _running_games(self) -> list[tuple[str, str]]:
        """``(profile, title)`` for every running game."""
        return [(p, self._game_title(p)) for p in self.controller.launching_profiles()]

    def _refresh_tray_tooltip(self) -> None:
        self._auto_update_tick()
        if self._tray is not None:
            self._tray.setToolTip(tooltip_text([t for _p, t in self._running_games()]))

    def _refresh_tray(self) -> None:
        """Rebuild the menu (it is short) and the tooltip."""
        if self._tray is None:
            return
        menu = self._tray_menu
        menu.clear()
        menu.addAction(i18n.tr("Show Nadare"), self._show_from_tray)
        games = self._running_games()
        if games:
            menu.addSeparator()
            for profile, title in games:
                menu.addAction(
                    i18n.tr("Stop {game}").format(game=title),
                    lambda p=profile, t=title: self._stop_from_tray(p, t),
                )
        menu.addSeparator()
        menu.addAction(i18n.tr("Quit Nadare"), self._quit_from_tray)
        self._tray.setToolTip(tooltip_text([t for _p, t in games]))

    def _on_tray_activated(self, reason) -> None:
        if reason != QSystemTrayIcon.ActivationReason.Trigger:
            return
        if self.isVisible() and not self.isMinimized():
            self._hide_to_tray()
        else:
            self._show_from_tray()

    def _show_from_tray(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _hide_to_tray(self) -> None:
        """Hide the window; Nadare keeps running and the icon brings it back."""
        # A late Safety check result must not pop the window back up; showEvent clears it.
        self._safety_hidden = True
        QApplication.setQuitOnLastWindowClosed(False)
        self.hide()

    def _stop_from_tray(self, profile: str, title: str) -> None:
        answer = QMessageBox.question(
            self,
            i18n.tr("Stop game"),
            i18n.tr("Stop {game}? Anything you have not saved in the game may be lost.").format(
                game=title
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._start(profile, "stop")

    def _quit_from_tray(self) -> None:
        """Quit like closing the window: a running game keeps running and Nadare goes after it."""
        titles = [t for _p, t in self._running_games()]
        if titles:
            answer = QMessageBox.question(
                self,
                i18n.tr("Quit Nadare"),
                i18n.tr(
                    "{games} is still running. The game keeps running and Nadare quits when it "
                    "closes. Quit Nadare?"
                ).format(games=", ".join(titles)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._close_for_good()

    def _close_for_good(self) -> bool:
        """Close even when closing normally hides Nadare in the tray; ``True`` when it quits now.

        ``False``: a question was cancelled, or a running game keeps Nadare until it ends.
        """
        self._tray_quitting = True
        self.close()  # a hidden window still gets its close event
        if not self._closing and not self._quit_after_games:
            self._tray_quitting = False  # the close was cancelled (a download question)
        return self._closing

    def _drop_tray(self) -> None:
        """Nadare is really closing: take the icon away now."""
        if self._tray is not None:
            self._tray.hide()
            timer = getattr(self, "_tray_timer", None)
            if timer is not None:
                timer.stop()
