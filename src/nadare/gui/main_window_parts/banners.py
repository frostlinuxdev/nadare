# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The graphics-driver banner and the notices banner.

Split out of :mod:`nadare.gui.main_window`; the code is unchanged.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any

from PyQt6.QtCore import (
    QTimer,
    QUrl,
)
from PyQt6.QtGui import QDesktopServices, QGuiApplication
from PyQt6.QtWidgets import QMessageBox

from ... import __version__
from ...core import (
    flatpakgl,
)
from .. import i18n, notify

log = logging.getLogger("nadare.gui.main_window")


def graphics_banner_text(result: Any) -> tuple[str, str] | None:
    """The startup banner for a Flatpak graphics problem, or None when all is well."""
    if result is None or result.ok:
        return None
    return result.summary, "Install" if result.refs else "Copy command"


class BannersMixin:
    """Mixin for :class:`MainWindow`; see the module text."""

    def _show_graphics_banner(self) -> None:
        """Warn at startup when the Flatpak lacks the host driver's graphics package."""
        found = flatpakgl.problem()
        shown = graphics_banner_text(found)
        if found is None or shown is None:
            return
        self._graphics_fix = found.fix
        self._graphics_refs = found.refs
        text, action = shown
        self.graphics_banner.show_message(text, action)

    def _reshow_graphics_banner(self, message: str) -> None:
        """Show the graphics banner again after Play was refused for it, even after Later.

        The refusal says the Install button is on the banner (#2379); ``message`` is the failed
        launch's text, which carries the problem's summary when the graphics check refused.
        """
        found = flatpakgl.problem()
        if found is None or found.ok or found.summary not in message:
            return
        if self.graphics_banner.message_label.text():
            self.graphics_banner.setVisible(True)  # keep Installing… / Try again / Restart
        else:
            self._show_graphics_banner()

    def _on_graphics_action(self) -> None:
        if self._graphics_restart:
            self._restart_for_graphics()
        elif self._graphics_refs:
            self._install_graphics()
        else:
            self._copy_graphics_fix()

    def _install_graphics(self) -> None:
        """Install the missing packages off the GUI thread, then report back."""
        refs = self._graphics_refs
        if not refs or self._installing_graphics:
            return
        self._installing_graphics = True
        self.graphics_banner.action_button.setEnabled(False)
        self.graphics_banner.action_button.setText("Installing…")

        def run() -> None:
            try:
                ok, message = flatpakgl.install_missing(refs)
            except Exception as exc:  # noqa: BLE001 - never leave the banner "Installing…" (b203)
                ok, message = False, f"Installing the graphics packages failed ({exc})."
            try:
                self.graphics_installed.emit(ok, message)
            except RuntimeError:
                pass  # the window closed before the install finished

        threading.Thread(target=run, name="nadare-flatpak-install", daemon=True).start()

    def _graphics_install_finished(self, ok: bool, message: str) -> None:
        self._installing_graphics = False
        self.graphics_banner.message_label.setText(message)
        button = self.graphics_banner.action_button
        button.setEnabled(True)
        button.setVisible(True)
        if ok:
            # Flatpak mounts the new packages only in a fresh instance: offer the restart
            # rather than telling people to find Quit (most users are not terminal people).
            self._graphics_refs = ()
            self._graphics_restart = True
            button.setText("Restart Nadare")
        else:
            # Keep the refs: a brand-new driver may only be waiting for Flathub.
            button.setText("Try again")

    def _graphics_restart_blocked(self) -> bool:
        removing = any(operation == "remove" for operation in self._busy.values())
        return bool(
            self.controller.mutating_profiles() or self.controller.launching_profiles() or removing
        )

    def _restart_for_graphics(self) -> None:
        """Quit and start a fresh Flatpak instance, unless a game or an install runs."""
        if self._graphics_restart_blocked():
            self._inform_busy_restart()
            return
        by_hand = i18n.tr(
            "Nadare could not restart itself. Quit it and open it again to use the new "
            "graphics packages."
        )
        if not flatpakgl.can_restart():
            QMessageBox.warning(self, i18n.tr("Restart Nadare"), by_hand)
            return
        if not self._close_window_for_update():
            return
        from .. import single_instance

        socket = str(single_instance.socket_path(single_instance.server_name()))
        if not flatpakgl.restart_nadare(socket):
            log.warning("graphics restart: the portal could not start a new Nadare")
            # The window is closed and its work stopped, so this one still quits.
            notify.send(
                i18n.tr("Nadare closed"),
                i18n.tr("Nadare could not restart itself. Open it again."),
            )
        self._quit_app()

    def _copy_graphics_fix(self) -> None:
        QGuiApplication.clipboard().setText(self._graphics_fix)
        self.graphics_banner.action_button.setText("Copied")

    def _start_notices_check(self, fresh_seconds: float | None = None) -> None:
        """Check wall time even in the tray, since Qt timers can pause during suspend."""
        from ...core import notices

        if getattr(self, "_notices_timer", None) is None:
            self._notices_timer = QTimer(self)
            self._notices_timer.setInterval(random.randint(30_000, 45_000))
            self._notices_timer.timeout.connect(self._start_notices_check)
            fresh_seconds = 0
        if not self.config.data.get("check_notices", True):
            self._notices_timer.stop()
            return
        if not self._notices_timer.isActive():
            self._notices_timer.start()
        now = time.time()
        elapsed = now - getattr(self, "_notice_checked_at", 0)
        if fresh_seconds is None and 0 <= elapsed < notices.FRESH_SECONDS:
            return
        if getattr(self, "_notice_busy", False):
            return
        self._notice_busy = True
        if fresh_seconds is None or fresh_seconds == 0:
            self._notice_checked_at = now
        # Every notice: which ones are for this player is only decided in the window.
        kwargs: dict[str, Any] = {"limit": None}
        if fresh_seconds is not None:
            kwargs["fresh_seconds"] = fresh_seconds

        def run() -> None:
            try:
                self.notices_found.emit(notices.load(**kwargs))
            except RuntimeError:
                pass  # the window closed before the feed arrived
            except Exception:  # noqa: BLE001 - a background check must never die
                log.debug("notices check failed", exc_info=True)
            finally:
                self._notice_busy = False

        threading.Thread(target=run, name="nadare-notices", daemon=True).start()

    def _start_holds_check(self) -> None:
        """Read the signed hold list once per start, off the GUI thread (#805)."""
        if not self.config.data.get("check_holds", True):
            return
        from ...core import holds

        def run() -> None:
            try:
                holds.load()
            except Exception:  # noqa: BLE001 - a background check must never die
                log.debug("holds check failed", exc_info=True)

        threading.Thread(target=run, name="nadare-holds", daemon=True).start()

    def _show_notice(self, items: Any) -> None:
        from ...core import notices

        kinds = {str(p.get("backend") or "") for p in self.config.profiles.values()}
        dismissed = self.config.data.get("dismissed_notices") or []
        self._notice = notices.pick(items, __version__, kinds, dismissed=dismissed)
        # The game page keeps its own list, dismissals or not (#2093).
        self.game.set_known_issues(items)
        self._show_notice_banner()

    def _offered_version(self) -> str | None:
        """The release the update check found, when Nadare can take the user to it."""
        info = getattr(self, "_update_info", None)
        return str(info.version) if info is not None else None

    def _notice_offers_update(self) -> bool:
        from ...core import notices

        notice = getattr(self, "_notice", None)
        return notice is not None and notices.update_fixes(notice, self._offered_version())

    def _show_notice_banner(self) -> None:
        """Show the picked notice; its button is "Update Nadare" when an update fixes it."""
        notice = getattr(self, "_notice", None)
        from ...core import notices

        kinds = {str(p.get("backend") or "") for p in self.config.profiles.values()}
        if notice is None or not notices.applies(notice, __version__, kinds):
            self.notice_banner.hide_banner()
            return
        message = notice.text
        if self._notice_offers_update():
            if getattr(self, "_notice_update_failed", False):
                action = "Retry"
                message = f"Update failed. {message}"
            else:
                action = "Update Nadare"
        else:
            action = "Learn more" if notice.link else ""
        self.notice_banner.show_message(
            message, action, dismissible=notice.severity != "block"
        )
        self._notice_held = self._notice_is_on_the_page(notice)
        if self._notice_held:
            self.notice_banner.hide_banner()

    def _notice_is_on_the_page(self, notice: Any) -> bool:
        """A game's notice stays off the bar while a game page is open.

        The game it is about lists it in its known issues, and another game has no use for it.
        One that blocks a game, or whose update failed, keeps the bar as well, and so does
        one about the open game that its page has no room to list (#2822).
        """
        if notice.severity == "block" or getattr(self, "_notice_update_failed", False):
            return False
        if not notice.kinds or self.stack.currentWidget() is not self.game:
            return False
        profile = self.config.profiles.get(self.game.profile) or {}
        if str(profile.get("backend") or "") not in notice.kinds:
            return True
        return any(row.notice.id == notice.id for row in self.game.known_issue_rows)

    def _notice_is_up(self) -> bool:
        """Shown, or held back only because the page says it (not dismissed)."""
        return not self.notice_banner.isHidden() or getattr(self, "_notice_held", False)

    def _sync_notice_banner(self) -> None:
        """Another page: the bar goes when that page has the notice and comes back after."""
        if self._notice_is_up():
            self._show_notice_banner()

    def _open_notice_link(self) -> None:
        if self._notice_offers_update():
            self._on_update_clicked()
            return
        link = self._notice.link if self._notice is not None else None
        if link and link.startswith("https://"):
            QDesktopServices.openUrl(QUrl(link))

    def _save_console_preference(self, expanded: bool) -> None:
        """Remember Show/Hide output for every game (#993)."""
        try:
            with self.config.locked():
                self.config.data["output_expanded"] = bool(expanded)
                self.config.save()
        except OSError:
            log.debug("could not remember the output choice", exc_info=True)

    def _dismiss_notice(self) -> None:
        if self._notice is None:
            return
        self.notice_banner.hide_banner()
        try:
            with self.config.locked():
                seen = [str(x) for x in (self.config.data.get("dismissed_notices") or [])]
                self.config.data["dismissed_notices"] = [*seen, self._notice.id][-100:]
                self.config.save()
        except OSError:
            log.debug("could not remember the dismissed notice", exc_info=True)
