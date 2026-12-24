# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The status badge, the account line and the action buttons.

Split out of :mod:`nadare.gui.game_view`; the code is unchanged.
"""

from __future__ import annotations

import re
import time

from PyQt6.QtWidgets import (
    QMessageBox,
)

from ...core import gamefacts, operation_policy, pending, playtime, steamsetup
from ...core.backends import (
    Status,
    self_updates,
    supports_update,
)
from ...core.gamefacts import InstallFacts, display_state, primary_operation
from ..i18n import tr
from ..theme import badge_style, set_state_property

#: What a backend says of a game that is not there; the page's first fact says it already.
_NOT_INSTALLED_LINE = re.compile(r".{1,120} is not installed yet\.?")
#: Primary button label for each operation.
PRIMARY_LABELS = {
    "install": "INSTALL",
    "update": "UPDATE",
    "login": "LOG IN",
    "launch": "PLAY",
    "stop": "PLAYING",
    "settings": "SET GAME FILE IN SETTINGS",
    "retry": "RETRY",
    "refresh": "REFRESH",
    "verify": "REFRESH",
    "remove": "REMOVE THIS GAME…",
    "use_found": "USE THE COPY ON DISK…",
}

#: The row button while the primary says UPDATE (#1907).
PLAY_WITHOUT_UPDATING = "Play without updating"
PLAY_WITHOUT_UPDATING_TIP = (
    "Start the version that is installed now. Some games refuse an outdated version "
    "and ask you to update first."
)


def _version_text(version: object, *, download: bool = False) -> str:
    """``v``-prefixed version for the pill row; some backends already include the ``v``.

    ``download`` marks a number that names the package Nadare downloads, not the build the
    game itself shows; the tooltip explains it, and "files" keeps it short next to the meta
    row's own "Direct download" wording.
    """
    text = str(version or "").strip()
    if not text:
        return ""
    # Only a number gets the v: a pending download is named in words ("HD files", #2373).
    text = f"v{text}" if text[0].isdigit() else text
    build, separator, _client = text.partition("+client-")
    parts = build.split(".")
    if separator and len(parts) > 4:
        text = ".".join(parts[:3]) + "…" + parts[-1]
    return f"{text} files" if download else text


#: The disabled primary button's tooltip while an operation that cannot be stopped runs.
CHECK_UNCANCELLABLE = "This check cannot be cancelled. Wait for it to finish."
UNCANCELLABLE = "This cannot be cancelled. Wait for it to finish."
#: Busy operations that cannot stop mid-flight, so their button must not offer CANCEL.
UNCANCELLABLE_OPERATIONS = frozenset(operation_policy.POLICIES) - operation_policy.operations_with(
    "cancellable"
)
_OPERATION_LABELS = {
    "set_remember": "Saving",
    "remove_qualities": "Removing old quality files",
    "run_external_tool": "Running the third-party tool",
    "restore_external_tool": "Restoring the Japanese text",
}


def uncancellable_tip(operation: str) -> str:
    """The disabled button's tooltip while an operation that cannot be stopped runs.

    Only a verify is a check; a patcher or a removal is not (b29 final review).
    """
    return CHECK_UNCANCELLABLE if operation.startswith("verify") else UNCANCELLABLE


def operation_label(operation: str) -> str:
    """Human-readable label for a running operation."""
    return _OPERATION_LABELS.get(operation, operation.replace("_", " ").capitalize())
#: Shown while another process holds this game's operation lock (r3b05/r3b07 F2).
BUSY_ELSEWHERE = (
    "Another Nadare window or command is installing, updating or removing this game. "
    "This page catches up when it is done."
)



def _sentence(text: str) -> str:
    """``text`` ending in a full stop, so a notice joined after it reads as a new sentence."""
    text = text.rstrip()
    return text if text.endswith((".", "!", "?", ":")) else f"{text}."

class StatusMixin:
    """Mixin for :class:`GameView`; see the module text."""

    # ---- status ------------------------------------------------------------
    def await_status(self) -> None:
        """Hold the primary action until the next status lands (it is about to change)."""
        if self._busy_op is None:
            self._awaiting_status = True
            self._refresh_actions()

    def stop_awaiting_status(self) -> None:
        """The awaited status will not come: show the last one again."""
        if self._awaiting_status:
            self._awaiting_status = False
            self._refresh_actions()

    def set_status(self, status: Status) -> None:
        self._awaiting_status = False
        self._apply_status(status)
        facts = gamefacts.CommonStatus.from_status(status)
        data = facts.extensions
        self._predownload_version = str(data.get("predownload_version") or "")
        self._predownload_ready = bool(data.get("predownload_ready"))
        self._refresh_predownload_button()
        self._refresh_actions()
        self._apply_sandbox()  # the switch locks while the game runs
        self._render_notice()  # it shows only while not installed

    def _apply_status(self, status: Status) -> None:
        self._status = status
        facts = gamefacts.CommonStatus.from_status(status)
        shown = display_state(status)
        if self._busy_op is None or facts.state == "error":
            # A status probe cancelled when an operation started can still deliver its
            # result; the busy pill says what is happening now and must stay until the
            # operation ends (#2068). A failure is not an idle state: it still takes the
            # pill at once (a failed launch must drop PLAYING), and so does the rest of
            # the page.
            self._set_badge(shown, facts.message)
        data = facts.extensions
        download = data.get("version_kind") == "download"
        version = _version_text(facts.version, download=download)
        latest = _version_text(facts.latest_version) if facts.update_available else ""
        if version and latest:
            version = f"{version} · {latest} available"
        played = playtime.human(playtime.total(self._profile)) if self._profile else ""
        if played:  # #1952
            played = tr("{time} played", time=played)
            version = f"{version} · {played}" if version else played
        self.version_label.setText(version)
        self.version_label.setVisible(bool(version))
        if "+client-" in str(facts.version) or "+client-" in str(facts.latest_version):
            full = str(facts.version or "")
            if latest:
                full += "\n" + tr("Available: {version}", version=facts.latest_version)
            self.version_label.setToolTip(full)
        elif download and version:
            self.version_label.setToolTip(
                tr(
                    "The version of the game files Nadare downloads. The game can show a "
                    "different build on its own screen."
                )
            )
        else:
            self.version_label.setToolTip("")
        self._mark_pending_quality(data.get("pending_quality"))
        self._set_account(status)
        self._set_detail(facts.message or "")
        # The notice folds to one line once the game is installed; the snapshot status
        # arrives after set_profile has already rendered the whole notice.
        self._render_notice()

    #: Added to "Resource quality: SD" while that tier is not downloaded yet (#1335).
    _PENDING_SUFFIX = " (not downloaded yet)"

    def _mark_pending_quality(self, pending: object) -> None:
        label = getattr(self, "choice_label", None)
        if label is None:
            return
        text = label.text().removesuffix(self._PENDING_SUFFIX)
        if pending and text:
            text += self._PENDING_SUFFIX
        label.setText(text)

    def _set_account(self, status: Status) -> None:
        """Say whether the account is logged in, for backends that track it."""
        facts = gamefacts.CommonStatus.from_status(status)
        known = facts.logged_in is not None and facts.state != "not_installed"
        self.account_label.setVisible(known)
        if known:
            text = "Logged in" if facts.logged_in else "Not logged in"
            account = facts.account
            if facts.logged_in and isinstance(account, str) and account:
                text += f" as {account}"
            self.account_label.setText(text)

    def _set_badge(self, state: str, message: str = "") -> None:
        pill_state, label = badge_style(state)
        self.badge.setText(label)
        set_state_property(self.badge, pill_state)
        self.badge.setToolTip(message or "")
        # The big button already says "Play" or "Playing"; say it here only when odd.
        self.badge.setVisible(state not in ("installed", "running"))

    def set_found_copy(self, path: str | None) -> None:
        """Offer ``path`` as an existing copy of the game shown on this page (#1293)."""
        self._found_copy = path or None
        facts = gamefacts.CommonStatus.from_status(self._status)
        if self._status is not None and facts.state == "not_installed":
            self._set_detail(facts.message or "")
        self._refresh_actions()

    def set_unfinished_removal(self, folders: list[str]) -> None:
        """Say that an Uninstall did not finish and ``folders`` are still on disk (r3b01 F1)."""
        self._unfinished_removal = list(folders)
        if self._status is not None:
            self._set_detail(gamefacts.CommonStatus.from_status(self._status).message or "")

    def set_busy_elsewhere(self, busy: bool) -> None:
        """Say another Nadare window or command is working on this game (r3b05/r3b07 F2)."""
        self._busy_elsewhere = bool(busy)
        if self._status is not None:
            self._set_detail(gamefacts.CommonStatus.from_status(self._status).message or "")
        self._refresh_actions()

    def _unfinished_removal_detail(self) -> str:
        if not self._unfinished_removal:
            return ""
        if not pending.shows_unfinished_removal(self._status):
            return ""
        return (
            "Uninstall did not finish; still on disk: "
            + ", ".join(self._unfinished_removal)
            + ". Open Settings > Uninstall or remove to finish deleting."
        )

    def _found_copy_detail(self) -> str:
        if not self._found_copy:
            return ""
        status = self._status
        if status is None or gamefacts.CommonStatus.from_status(status).state != "not_installed":
            return ""
        return (
            f"Nadare found this game in another folder: {self._found_copy}. "
            "Use it instead of downloading it again."
        )

    def _set_detail(self, text: str) -> None:
        if self._busy_op is not None:
            # Backend status and recovery hints describe the idle game, not this operation.
            text = self._operation_detail
            self.detail_label.setText(text)
            # These have no counters: the strip below shows this same step.
            uncounted = self._busy_op in ("launch", "login", "logout")
            self.detail_label.setVisible(bool(text) and not uncounted)
            return
        if self._busy_elsewhere:
            # The backend's "incomplete, click RESUME" describes files another process is
            # still writing; every action it suggests would end in the busy error.
            text = BUSY_ELSEWHERE
            self.detail_label.setText(text)
            self.detail_label.setVisible(True)
            return
        if not self.badge.isHidden() and _NOT_INSTALLED_LINE.fullmatch(text):
            text = ""  # the first fact says it; hints about the files still follow
        found = self._found_copy_detail()
        if found:
            text = f"{found} {text}" if text else found
        unfinished = self._unfinished_removal_detail()
        if unfinished:
            text = f"{_sentence(text)} {unfinished}" if text else unfinished
        data = gamefacts.CommonStatus.from_status(self._status).extensions
        leftover = data.get("leftover_files")
        if isinstance(leftover, int) and not isinstance(leftover, bool) and leftover > 0:
            hint = (
                f"{leftover} file(s) from an older version are still in the game folder. "
                "Press Repair files to remove them."
            )
            text = f"{text} {hint}" if text else hint
        update = gamefacts.update_size_line(data)
        if update:
            text = f"{text} {update}" if text else update
        self.detail_label.setText(text)
        # "Not installed" twice, one line above the other, says nothing new.
        repeats = text.strip(" .").casefold() == self.badge.text().strip().casefold()
        self.detail_label.setVisible(bool(text) and not (repeats and not self.badge.isHidden()))

    # ---- primary action ----------------------------------------------------
    def _primary_op(self) -> str | None:
        if self._busy_op is not None or self._awaiting_status:
            return None
        return self._idle_primary_op()

    def _idle_primary_op(self) -> str | None:
        """What the main button does when nothing runs."""
        status = self._status
        # A copy on disk is window knowledge, not a backend status: offer it before INSTALL.
        facts = gamefacts.CommonStatus.from_status(status)
        if self._found_copy and status is not None and facts.state == "not_installed":
            return "use_found"
        if facts.state == "error" and facts.extensions.get("storage_missing") is True:
            return "refresh"
        if facts.install.offers_resume() and facts.extensions.get("older_file_list"):
            return "verify"  # Read the list again. A status refresh only reads the cache.
        return primary_operation(status)

    def _check_can_stop(self) -> bool:
        """A direct game's Check game files reads files and stops on Cancel (#2281)."""
        from ...core.backends import verify_cancellable

        return str(self._busy_op or "").startswith("verify") and verify_cancellable(
            str(self._profile_data.get("backend") or "")
        )

    def _show_account_button(self) -> None:
        """Show Log in or Log out, whichever applies; both when the backend cannot tell.

        Log in stays away while the main button logs in already.
        """
        login = logout = False
        if self._account_supported and self._status is not None:
            facts = gamefacts.CommonStatus.from_status(self._status)
            by_primary = self._paused_op is None and self._idle_primary_op() == "login"
            login = not facts.logged_in and not by_primary
            # An expired saved login is still a saved login: Log out clears it.
            logout = facts.logged_in is not False or facts.login_expired
        self.login.setVisible(login)
        self.logout.setVisible(logout)

    def _refresh_actions(self) -> None:
        self._show_account_button()
        self._refresh_steam_setup()
        self._apply_sandbox_lock()
        self._refresh_predownload_button()
        self.queue_row.setVisible(self._busy_op is not None and self._queue_waiting)
        if self._busy_op is not None:
            if self.primary.toolTip() == BUSY_ELSEWHERE:
                # Play without updating stays on while busy elsewhere; what it starts must not
                # keep this tip (final review 3). The uncancellable tips stay: _on_busy sets them.
                self.primary.setToolTip("")
            self.pause_button.setVisible(self._can_pause())
            self.cancel_paused_button.setVisible(False)
            # An error event can arrive before the worker's final failure signal.
            # Offer Stop during a launch, or Cancel once its failure is known.
            running = self._busy_op == "launch" and getattr(self._status, "state", None) != "error"
            # Remove runs outside the controller: there is nothing to cancel.
            removing = self._busy_op == "remove"
            self.stop_button.setVisible(running or self._busy_op == "stop")
            if running:
                self.primary.setText("PLAYING")
                self.primary.setObjectName("Playing")
                self.primary.setEnabled(False)
            elif removing:
                self.primary.setText(tr("REMOVING…"))
                self.primary.setObjectName("Danger")
                self.primary.setEnabled(False)
            elif self._busy_op in UNCANCELLABLE_OPERATIONS and not self._check_can_stop():
                # Uncancellable operations cannot stop safely, so never offer CANCEL (#2268).
                self.primary.setText(f"{operation_label(self._busy_op).upper()}…")
                self.primary.setToolTip(uncancellable_tip(self._busy_op))
                self.primary.setObjectName("Danger")
                self.primary.setEnabled(False)
            else:
                self.primary.setText(tr("CANCEL"))
                self.primary.setObjectName("Danger")
                self.primary.setEnabled(True)
            self._polish(self.primary)
            for button in (
                self.login,
                self.logout,
                self.update_btn,
                self.verify,
                self.quick_check_btn,
                self.repair_btn,
            ):
                button.setEnabled(False)
            return

        self.pause_button.setVisible(False)
        self.cancel_paused_button.setVisible(self._paused_op is not None)
        op = self._primary_op()
        self.stop_button.setVisible(op == "stop" and self._paused_op is None)
        self.primary.setObjectName("Playing" if op == "stop" else "Primary")
        self._polish(self.primary)
        if self._paused_op is not None:
            self.primary.setText("RESUME")
            self.primary.setEnabled(True)
        elif op is None:
            # No status yet: a neutral, disabled skeleton, never CANCEL.
            self.primary.setText(PRIMARY_LABELS["launch"])
            self.primary.setEnabled(False)
        else:
            interrupted = op == "install" and InstallFacts.from_status(
                self._status
            ).offers_resume()
            self.primary.setText("RESUME" if interrupted else PRIMARY_LABELS.get(op, op.upper()))
            # Even "SET GAME FILE IN SETTINGS" is a real action: it opens Settings.
            # PLAYING is a state, not an action: the x next to it stops the game.
            self.primary.setEnabled(op != "stop")

        # The status before the operation is stale until the re-probe lands.
        status = None if self._awaiting_status else self._status
        install = InstallFacts.from_status(status)
        installed = install.state() == "complete"
        running = gamefacts.is_running(status)
        # Signing in does not need the game files: STOVE and the login page are
        # remote, and an install started later keeps the saved login.
        facts = gamefacts.CommonStatus.from_status(status)
        # A backend whose sign-in runs the game's own service (NIKKE) says it needs the install.
        can_login = facts.can_login
        paused = self._paused_op is not None
        self.login.setEnabled(bool(status) and not running and can_login and not paused)
        label = facts.login_label
        self.login.setText(label if isinstance(label, str) and label else "Log in")
        self.login.setToolTip(
            "Resume or cancel the paused download first."
            if paused
            else ""
            if can_login
            else "Install the game first, then log in."
        )
        # Log out only needs an idle account: it must be reachable even when the
        # game is not installed (e.g. to drop a saved login), unless the backend
        # knows there is no sign-in to drop.
        # An expired saved login is still a saved login: Log out clears it.
        signed_out = facts.logged_in is False and not facts.login_expired
        self.logout.setEnabled(bool(status) and not running and not signed_out and not paused)
        self.logout.setToolTip("Resume or cancel the paused download first." if paused else "")
        kind = str(self._profile_data.get("backend") or "")
        can_update = supports_update(kind)
        if not facts.can_update:
            can_update = False
        # Update starts its own download, which would drop the paused one's RESUME entry.
        if op == "update" and self._paused_op is None:
            # The primary already updates: this one plays the installed version (#1907).
            self._update_btn_op = "launch"
            self.update_btn.setText(tr(PLAY_WITHOUT_UPDATING))
            self.update_btn.setEnabled(installed and not running)
            self.update_btn.setToolTip(tr(PLAY_WITHOUT_UPDATING_TIP))
        else:
            self._update_btn_op = "update"
            self.update_btn.setText(tr("Update"))
            self.update_btn.setEnabled(
                installed and not running and can_update and self._paused_op is None
            )
            self.update_btn.setToolTip(
                "Resume or cancel the paused download first."
                if can_update and self._paused_op
                else ""
                if can_update
                else _self_update_tip()
                if self_updates(kind)
                else "Nadare cannot update this game; update it in Steam or its own launcher."
            )
        self.verify.setEnabled(
            bool(status)
            and not running
            and facts.state not in ("error", "not_installed")
            and self._paused_op is None
        )
        # Verify and Repair start their own operation, which would drop the paused download
        # (its RESUME entry), so they wait until it is resumed or cancelled (#855).
        paused_tip = "Resume or cancel the paused download first."
        self.verify.setToolTip(paused_tip if self._paused_op else self._verify_tip)
        can_repair = facts.can_repair
        self.repair_btn.setEnabled(self.verify.isEnabled() and can_repair)
        self.repair_btn.setToolTip(
            paused_tip
            if self._paused_op
            else _self_update_tip()
            if self_updates(kind) and not can_repair
            else self._repair_tip
        )
        if facts.extensions.get("update_interrupted"):
            tip = tr("Resume the interrupted update first.")
            self.update_btn.setToolTip(tip)
            self.repair_btn.setToolTip(tip)
        older = facts.extensions.get("older_file_list")
        if isinstance(older, str) and not paused:
            self.update_btn.setToolTip(older)
            self.repair_btn.setToolTip(older)
        self.quick_check_btn.setVisible(facts.can_quick_check)
        self.quick_check_btn.setEnabled(self.verify.isEnabled() and facts.can_quick_check)
        self.quick_check_btn.setToolTip(paused_tip if self._paused_op else self._quick_check_tip)
        if self.primary.toolTip() in (BUSY_ELSEWHERE, CHECK_UNCANCELLABLE, UNCANCELLABLE):
            # Left from a finished operation (or another game's); set again below when it still
            # applies. Play stays on while busy elsewhere, so clear it there too (b29 review 2).
            self.primary.setToolTip("")
        if self._busy_elsewhere and self._paused_op is None:
            # Play stays: a predownload elsewhere allows it, and launch checks the lock itself.
            if op not in ("launch", "stop"):
                self.primary.setEnabled(False)
                self.primary.setToolTip(BUSY_ELSEWHERE)
            # Play without updating is a launch, which stays as well.
            playing_row = self._update_btn_op == "launch"
            for button in (self.update_btn, self.verify, self.quick_check_btn, self.repair_btn):
                if button is self.update_btn and playing_row:
                    continue
                button.setEnabled(False)
                button.setToolTip(BUSY_ELSEWHERE)

    def _refresh_steam_setup(self) -> None:
        """Set up is offered only for a known Steam game with no operation running."""
        self.steam_setup_btn.setVisible(self._steam_setup_available())
        self._apply_patch_switch()
        self._apply_external_row()

    def _steam_setup_available(self) -> bool:
        if self._busy_op is not None:
            return False
        status = self._status
        if gamefacts.is_running(status):
            return False  # the runner step closes Steam, which would end the play session
        if str(self._profile_data.get("backend") or "") != "steam":
            return False
        data = self._profile_data
        extra = data.get("extra")
        app_id = data.get("steam_app_id") or data.get("app_id")
        if not app_id and isinstance(extra, dict):
            app_id = extra.get("steam_app_id") or extra.get("app_id")
        return bool(app_id) and steamsetup.game_for(str(app_id)) is not None

    def _on_primary(self) -> None:
        if self._busy_op is not None:
            if time.monotonic() < self._primary_grace_until:
                # The first click of a double-click already started the job; the
                # button turned into CANCEL/STOP under the user's finger.
                return
            # PLAYING is disabled, so this is a CANCEL for every other operation.
            if self._busy_op != "launch":
                self.cancel_requested.emit()
            return
        if self._paused_op is not None:
            self.resume_requested.emit()
            return
        op = self._primary_op()
        if op == "retry" and self._failed_op is not None:
            self.action_requested.emit(self._failed_op)
        elif op == "refresh" and self._storage_unsure_path():
            path = self._storage_unsure_path()
            choice = self._ask_unsure_drive(path)
            if choice == "removed":
                self._awaiting_status = True
                self._refresh_actions()
                self.removed_here_requested.emit(self._profile, path)
            elif choice == "check":
                self._awaiting_status = True
                self._refresh_actions()
                self.action_requested.emit("status")
        elif op in ("retry", "refresh"):
            # Show CHECKING (primary disabled) until the status lands: a second
            # click used to race the first and open a modal "Busy" (#624).
            self._awaiting_status = True
            self._refresh_actions()
            self.action_requested.emit("status")
        elif op == "use_found":
            self.found_copy_requested.emit(self._profile)
        elif op == "settings":
            self.settings_requested.emit()
        elif op == "remove":
            self.remove_requested.emit(self._profile)
        elif op:
            self.action_requested.emit(op)

    def _storage_unsure_path(self) -> str:
        """The missing path when the drive-missing state is a guess, else "" (#2368)."""
        data = getattr(self._status, "data", None) or {}
        if data.get("storage_missing") is True and data.get("storage_unsure") is True:
            return str(data.get("missing_path") or "")
        return ""

    def _ask_unsure_drive(self, path: str) -> str:
        """Ask whether an empty folder is a drive that is not connected or a removed game.

        Returns ``"check"``, ``"removed"`` or ``""`` (cancelled).
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("Game folder not found"))
        box.setText(
            tr(
                "{path} is missing or empty.\n\nIf the game is on a drive that is not "
                "connected, connect the drive, then press Check again.\n\nIf you removed the "
                "game, choose Reinstall: Nadare then shows it as not installed.",
                path=path,
            )
        )
        check = box.addButton(tr("Check again"), QMessageBox.ButtonRole.AcceptRole)
        removed = box.addButton(
            tr("Reinstall"), QMessageBox.ButtonRole.ActionRole
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(check)
        box.exec()
        clicked = box.clickedButton()
        if clicked is check:
            return "check"
        if clicked is removed:
            return "removed"
        return ""

    def _on_stop_clicked(self) -> None:
        if self._busy_op == "stop":
            self.action_requested.emit("stop")
            return
        if time.monotonic() < self._primary_grace_until:
            return  # the second click of the double-click that started the game
        answer = QMessageBox.question(
            self,
            "Stop game",
            f"Stop {self.title.text()}? Anything you have not saved in the game may be lost.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            # The backend's stop operation, not the generic cancel path.
            self.action_requested.emit("stop")


def _self_update_tip() -> str:
    """Update and Repair, greyed out for a game that does both itself (osu!, #2127)."""
    return tr(
        "This game updates and repairs itself when it closes; Nadare leaves that to it."
    )
