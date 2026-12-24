# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""What the game page shows while an operation runs, pauses, ends or fails.

Split out of :mod:`nadare.gui.game_view`; the code is unchanged.
"""

from __future__ import annotations

import re
import time

from ...core import gamefacts, operation_policy, runner_failures
from ...core.eta import format_eta, format_speed
from ...core.events import Event
from ...core.exitcode import STOPPED_EXIT_CODES, crash_signal, play_time
from ...core.winecrash import WineCrash
from ..i18n import tr

#: User-facing operation names used in dialogs (never the raw operation id).
OPERATION_TITLES = {
    "install": "Installing",
    "update": "Updating",
    "repair": "Repairing",
    "remake_prefix": "Rebuilding the Wine prefix",
    "launch": "Launching",
    "verify": "Checking game files",
    "verify_quick": "Checking file sizes",
    "login": "Logging in",
    "status": "Checking",
    "remove": "Removing",
    "remove_qualities": "Removing old quality files",
    "apply_patch": "Applying the patch",
    "update_patch": "Updating the patch",
    "remove_patch": "Removing the patch",
    "run_external_tool": "Running the third-party tool",
    "restore_external_tool": "Restoring the Japanese text",
}


def start_label(operation: str) -> str:
    """The step text when ``operation`` starts: the patch operations get their title, the
    others keep the plain verb they always showed."""
    if operation.endswith("_patch") or operation.endswith("_external_tool"):
        return operation_title(operation)
    return operation.capitalize()


def operation_title(operation: str) -> str:
    """Friendly title for ``operation``; unknown ids degrade readably."""
    return OPERATION_TITLES.get(operation, operation.capitalize())

#: Busy operation -> pill state shown while it runs.
_BUSY_STATES = {
    "install": "installing",
    "update": "updating",
    "repair": "repairing",
    "remake_prefix": "rebuilding",
    "launch": "launching",
    "login": "login",
    "verify": "verifying",
    "verify_quick": "verifying",
    "stop": "stopping",
    "uninstall": "uninstalling",
    "remove": "uninstalling",
    "set_remember": "saving",
    "logout": "logging out",
    "remove_qualities": "cleaning",
    "apply_patch": "updating",
    "update_patch": "updating",
    "remove_patch": "updating",
    # Not "updating": with another game updating, that read as its update on this page (#2065).
    "run_external_tool": "translating",
    "restore_external_tool": "restoring",
}

#: Operations that report no progress: their bar is the busy animation from the start.
_NO_PROGRESS = frozenset({"remove", "run_external_tool", "restore_external_tool"})

#: A second click right after a button turns into CANCEL must not cancel the new job.
_CANCEL_GRACE_S = 0.5

#: A game that exits non-zero after at least this long had a real session; a quicker
#: non-zero exit is a failed launch. Stop-requested signal codes are always normal.
_LAUNCH_EXIT_GRACE_S = 30.0
#: A game without a graphics driver may wait on its own error window before it ends. After this
#: long it was a real session, and the Vulkan line came from something else (#2778).
_NO_DRIVER_EXIT_S = 300.0
#: How the kernel32 stop of a runner too old for the game ends; the driver is not its cause.
_OLD_RUNNER_EXIT = 222
#: How long a Wine abort seen before the game started waits before its box shows: Wine prints
#: the module table after the crash line, and the box names the module from it (#2161).
_WAITING_CRASH_SETTLE_MS = 1500

_PAUSED_TEXT = "Paused. Everything downloaded so far is kept."

#: Operations whose success makes the status shown before them out of date.
_STATE_CHANGING = operation_policy.operations_with("state_changing") | {"uninstall"}

#: Operations whose success is said on the progress line afterwards: OUTPUT is folded (#993),
#: so its "done" line alone would leave no sign that an install or update worked.
_ANNOUNCED_ON_SUCCESS = operation_policy.operations_with("announce_success")

#: A backend's own last line for a launch (CZN); the page then adds no second one.
_GAME_END_LINES = frozenset(
    {"game exited normally", "game stopped", "steam returned without starting the game"}
)

#: Operations the failure dialog and the RETRY button can run again as they were.
_RETRYABLE = operation_policy.operations_with("retryable")


#: The file sync's own summary line (``direct`` and Arknights backends): what a sync changed.
_SYNC_SUMMARY = re.compile(r"synced (\d+) item\(s\), (\d+) already up to date")
#: The update receipt (``direct.update_receipt``): the version really changed.
_UPDATE_RECEIPT = re.compile(r"update (\S+) -> (\S+):")
#: A backend's launch step: the game is starting, so a post-download bar has done its job.
_LAUNCHING_STEP = re.compile(r"\blaunching\b")


def result_line(
    operation: str,
    last_done: str,
    sync: tuple[int, int] | None,
    versions: tuple[str, str] | None = None,
) -> str:
    """What the progress line says after ``operation`` succeeded (user sim r2 #6).

    A sync summary says what really happened (nothing to fix, N files fixed, already up to
    date); without one the backend's own "done" line, else "<operation> finished".
    """
    if operation == "update" and versions is not None:
        return f"Update finished: {versions[0]} -> {versions[1]}"
    if sync is not None and operation in ("repair", "update"):
        changed, kept = sync
        files = "file" if changed == 1 else "files"
        if operation == "repair":
            if changed == 0:
                return f"Repair finished: nothing needed fixing ({kept} checked)"
            return f"Repair finished: {changed} {files} fixed"
        if changed == 0:
            return "Already up to date: nothing to download"
        return f"Update finished: {changed} {files} updated"
    return last_done or f"{operation_title(operation)} finished"


def can_pause_kind(kind: str) -> bool:
    """Whether installs of backend ``kind`` resume from what is already on disk."""
    from ...core.backends import supports_resume

    return supports_resume(kind)


#: Progress stages that count bytes, so a rate means something. A Sophon install reports
#: "install" while it downloads chunks; it had no rate at all (#2196).
_RATE_STAGES = frozenset({"download", "install"})


class BusyMixin:
    """Mixin for :class:`GameView`; see the module text."""

    # ---- lifecycle ---------------------------------------------------------
    def set_busy(
        self,
        operation: str,
        *,
        waiting_crash_shown: bool = False,
        started_at: float | None = None,
    ) -> None:
        """Mark ``operation`` as running and start the elapsed clock.

        ``started_at`` (``time.monotonic``) is for a page that comes back to an operation
        already running: its clock goes on instead of starting again.
        """
        resumed = self._paused_op is not None
        self._paused_op = None
        self._failed_op = None
        self._last_done = ""
        self._last_sync = None  # (changed, unchanged) from the sync summary, if any
        self._last_versions = None  # (old, new) from an update receipt, if any
        self._queue_waiting = False
        # A user operation supersedes a pending status wait: if it is cancelled while still
        # queued, the status worker it detached never reports back (Neon, 2026-11-27).
        self._awaiting_status = False
        self._busy_op = operation
        self._operation_detail = operation_title(operation)
        self._set_detail("")
        if operation == "launch":
            self._wine_crash = WineCrash()
            self._game_seen = False  # the backend saw the game's own process (#2163)
            # "" until Wine aborts before the game started, then "pending" until the box
            # shows ("shown"); a pending crash still counts when the launch is stopped (#2161).
            self._waiting_crash = "shown" if waiting_crash_shown else ""
            self._waiting_crash_timer().stop()
            self._launch_runner = {}  # what this launch runs on, once the backend says (#1732)
            # What this launch has is fixed now; the switch can change later, the process cannot.
            # Only a guess until the backend reports: never one the machine cannot keep.
            self._sandbox_active = bool(
                self._sandbox_supported
                and self.sandbox.isChecked()
                and self._sandbox_ready
                and not self._sandbox_blocked
            )
            self._launch_sandboxed = self._sandbox_active  # kept for the box after the end
        self._primary_grace_until = time.monotonic() + _CANCEL_GRACE_S
        self.news_frame.setVisible(False)
        self._sync_news_strip()
        self._started_at = time.monotonic() if started_at is None else started_at
        self._last_step_at = 0.0
        self._download_finished = False
        # Remove and the third-party tools send no progress events: show the busy animation,
        # not a dead 0% (#2065: CPDD's 0% bar read as another game's stalled update).
        self.progress.setRange(0, 0 if operation in _NO_PROGRESS else 100)
        self.progress.setVisible(operation != "launch")
        self.progress.setValue(0)
        self.step_label.setText(
            tr("Starting…")
            if operation == "launch"
            else "Removing…"
            if operation == "remove"
            else "Resuming: checking what is already downloaded…"
            if resumed
            else start_label(operation)
        )
        if resumed:
            self._append_line("resumed", "status")
        self._tick()
        self._set_badge(
            "running" if operation == "launch" else _BUSY_STATES.get(operation, "installing"), ""
        )
        self._hide_qr()
        self._timer.start()
        self._set_console_expanded(self._console_preference)
        self._refresh_actions()

    def set_waiting(self, operation: str, ahead: int = 0, can_now: bool = False) -> None:
        """Show that ``operation`` waits for another install to finish (#770).

        ``ahead`` is how many waiting installs come before this one; ``can_now`` whether the
        running one can be paused so this one starts at once.
        """
        self.set_busy(operation)
        self._timer.stop()
        self.elapsed_label.setText("")
        self.progress.setRange(0, 0)  # the busy animation: nothing is downloading yet
        self._queue_waiting = True
        self._set_badge("waiting", "")  # not INSTALLING: nothing of it runs yet
        self.set_queue_position(ahead, can_now)
        self._append_line("waiting for another install to finish", "status")

    def set_queue_position(self, ahead: int, can_now: bool) -> None:
        """Update the waiting message and which queue buttons make sense."""
        if ahead > 0:
            noun = "install" if ahead == 1 else "installs"
            self.step_label.setText(f"Waiting · {ahead} {noun} ahead of this one")
        else:
            self.step_label.setText("Waiting for another install to finish…")
        self.queue_next_btn.setVisible(ahead > 0)
        self.queue_now_btn.setVisible(can_now)
        self._refresh_actions()

    def _on_skip_clicked(self) -> None:
        # Hide first: a second click must not skip whatever step comes next.
        self.skip_button.setHidden(True)
        self.skip_step_requested.emit()

    def _clear_busy_progress(self) -> None:
        """Return the progress area to its idle shape when an operation ends."""
        self._queue_waiting = False
        self._sandbox_active = None
        self._download_finished = False
        self._apply_sandbox()
        self.skip_button.setHidden(True)
        self.progress.setRange(0, 100)  # never leave the busy animation running
        self.progress.setValue(0)
        self.progress.setVisible(False)
        self._eta.reset()
        self._speed.reset()
        self.progress.setFormat("%p%")
        self.step_label.setText("")
        self.elapsed_label.setText("")
        self._started_at = 0.0

    def finish(self, operation: str, exit_code: int) -> None:
        """Stop the clock and report the result."""
        from ..workers import BACKGROUND

        # Snapshot what ended before clearing the busy state: whether STOP was
        # requested while the game ran, and how long it ran for.
        stop_requested = self._busy_op == "stop"
        retry_op = operation if operation in _RETRYABLE else None
        # Preparation (runner download, prefix setup) is not play time: count from the
        # last phase step, which a launch emits right before it starts the game.
        since = self._last_step_at or self._started_at
        elapsed = time.monotonic() - since if since else 0.0
        # A background refresh ending must not drop a pause on this page.
        if operation not in BACKGROUND:
            self._paused_op = None
        # Nor the result of the operation before it: every success starts a status re-probe,
        # and its end wiped "✓ Repair finished" at once (user sim r2 #6).
        kept_result = (
            self.step_label.text()
            if operation in BACKGROUND and self._busy_op is None
            and self.step_label.text().startswith("✓ ")
            else ""
        )
        self._busy_op = None
        self._clear_busy_progress()
        if kept_result:
            self.step_label.setText(kept_result)
        self.news_frame.setVisible(self._news_shown)
        self._sync_news_strip()
        self._timer.stop()
        self._hide_qr()
        self._tick()
        self._awaiting_status = exit_code == 0 and operation in _STATE_CHANGING
        self._restore_badge()
        self._refresh_actions()
        if operation in BACKGROUND and self._paused_op is not None:
            # The pause survives a background refresh, and so does its message (#1207 b160).
            self.step_label.setText(_PAUSED_TEXT)
        if operation == "launch":
            self._waiting_crash_timer().stop()
            waiting_crash = getattr(self, "_waiting_crash", "")
            self._waiting_crash = ""
            if waiting_crash == "shown":
                # Reported and counted while the launch still waited (#2161): one box is enough.
                self._append_line(f"Game closed (exit code {exit_code})", "status")
                return
            crash = "" if stop_requested else crash_signal(exit_code)
            fast_failure = (
                not stop_requested and exit_code != 0
                and exit_code not in STOPPED_EXIT_CODES and elapsed < _LAUNCH_EXIT_GRACE_S
            )
            success = not stop_requested and (
                exit_code == 0 or (elapsed >= _LAUNCH_EXIT_GRACE_S and not crash)
            )
            wine_crash = getattr(self, "_wine_crash", None)
            # Wine aborting before the game started is a startup failure even when the player
            # then stopped the launch that kept waiting for it (#2161).
            startup_wine_crash = wine_crash is not None and wine_crash.detected and (
                fast_failure or waiting_crash == "pending"
            )
            no_driver = (
                wine_crash is not None and wine_crash.no_graphics_driver
                and exit_code not in (0, _OLD_RUNNER_EXIT)
                and (fast_failure or startup_wine_crash or elapsed < _NO_DRIVER_EXIT_S)
            )
            facts = getattr(self, "_launch_runner", None) or {}
            runner_notice = runner_failures.record_result(
                self._profile, str(facts.get("runner") or ""),
                "neutral" if no_driver
                else "failure" if fast_failure or startup_wine_crash
                else "success" if success else "neutral",
                wine_crash=startup_wine_crash and not no_driver,
            )
            if exit_code == 0:
                if self._last_done.lower() not in _GAME_END_LINES:  # CZN says it itself
                    if not stop_requested and elapsed < _LAUNCH_EXIT_GRACE_S:
                        # A publisher launcher hands the game to another process and exits 0 at
                        # once: the game keeps running, so it did not "exit normally" (#1554).
                        self._append_line(
                            f"The launcher closed after {play_time(elapsed)}; "
                            "the game may still be running.",
                            "status",
                        )
                    else:
                        self._append_line("game exited normally", "done")
                return
            if no_driver and not stop_requested and exit_code not in STOPPED_EXIT_CODES:
                self.show_error(
                    "The game could not start", self._no_driver_text(),
                    retry_op=retry_op, failed=True,
                )
                return
            runner_note, other_runner = self._runner_note()
            broken_runner = self._broken_runner_text(facts) if runner_notice else ""
            if not stop_requested and wine_crash is not None and wine_crash.detected:
                module = wine_crash.module
                message = (
                    f"The game crashed inside {module} (Wine)"
                    if module else "The game crashed (Wine)"
                )
                # A startup Wine crash also counts against the runner (#1733): its one-time
                # notice goes in this box, or it would be used up unseen.
                tail = (f" {broken_runner}" if broken_runner
                        else f"{runner_note} Open the logs for details.")
                self.show_error(
                    "The game crashed",
                    f"{message}, exit code {exit_code}.{tail}",
                    retry_op=retry_op,
                    failed=True,
                    settings=other_runner,
                )
                return
            if crash and elapsed >= _LAUNCH_EXIT_GRACE_S:
                # A real session that ended in a crash signal is not a normal quit (#1031).
                self.show_error(
                    "The game crashed",
                    f"The game crashed ({crash}, exit code {exit_code}) after "
                    f"{play_time(elapsed)}.{runner_note} Open the logs for details.",
                    retry_op=retry_op,
                    failed=True,
                    settings=other_runner,
                )
                return
            # Many Wine/Proton games and launchers exit non-zero on quit, and
            # STOP ends them with a signal code. Neither is a failed launch.
            if (
                stop_requested
                or exit_code in STOPPED_EXIT_CODES
                or elapsed >= _LAUNCH_EXIT_GRACE_S
            ):
                self._append_line(f"Game closed (exit code {exit_code})", "status")
                return
            if broken_runner:
                self.show_error(
                    "This runner may be broken",
                    broken_runner,
                    retry_op=retry_op, failed=True, settings=other_runner,
                )
                return
            # A launch that failed at once: say what it ran on (#1732).
            self.show_error(
                "Operation failed",
                f"{operation_title(operation)} did not finish (exit code {exit_code})."
                f"{runner_note} Open the logs for details.",
                retry_op=retry_op,
                failed=True,
                settings=other_runner,
            )
            return
        if exit_code == 0 and operation in _ANNOUNCED_ON_SUCCESS:
            done = result_line(
                operation, self._last_done, self._last_sync, self._last_versions
            )
            self.step_label.setText(f"✓ {done}")  # cleared by the next operation
        if exit_code != 0:
            self.show_error(
                "Operation failed",
                f"{operation_title(operation)} did not finish (exit code {exit_code}). "
                "Open the logs for details.",
                retry_op=retry_op,
                failed=True,
            )

    def _waiting_crash_timer(self):
        """The single-shot timer that shows a crash seen while the launch waits (#2161)."""
        timer = getattr(self, "_crash_timer", None)
        if timer is None:
            from PyQt6.QtCore import QTimer

            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._report_waiting_crash)
            self._crash_timer = timer
        return timer

    def _broken_runner_text(self, facts: dict) -> str:
        """The one-time several-games notice (#1733) for the runner in ``facts``."""
        name = str(facts["runner"])
        default = str(facts.get("runner_default") or "the recommended runner")
        advice = (
            " This is already the recommended runner. Open the logs for details."
            if facts.get("runner_recommended") else
            f" Try the recommended runner ({default}): in this game's settings, "
            "set Runner to Default · recommended."
        )
        return (
            f"Different games failed at startup on {name} in the last 24 hours."
            f" This runner may be broken.{advice}"
        )

    def _no_driver_text(self) -> str:
        """What to do when the launch found no graphics driver (#2778)."""
        text = (
            "The game could not reach your graphics driver. Restart your PC, above all after a "
            "driver update. If it still fails, check that the graphics driver is installed."
        )
        if getattr(self, "_launch_sandboxed", False):
            text += " You can also try once with the Sandbox off."
        return text

    def _report_waiting_crash(self) -> None:
        """Wine aborted before the game started and the launch is still waiting: say so now.

        umu does not always exit when wineboot aborts, so the exit-time box (#1734) would only
        come when the player gives up; the crash is counted against the runner here (#1733,
        #2162) so a stop afterwards does not lose it (#2161).
        """
        crash = getattr(self, "_wine_crash", None)
        if (
            self._busy_op != "launch"
            or self._waiting_crash != "pending"
            or self._game_seen
            or crash is None
            or not crash.detected
        ):
            return
        self._waiting_crash = "shown"
        if self._profile:
            self.waiting_crash_reported.emit(self._profile)
        if crash.no_graphics_driver:
            self.show_error("The game could not start", self._no_driver_text(), None, failed=True)
            return
        facts = getattr(self, "_launch_runner", None) or {}
        name = str(facts.get("runner") or "")
        notice = runner_failures.record_result(self._profile, name, "failure", wine_crash=True)
        runner_note, other_runner = self._runner_note()
        missing = crash.missing_export
        redownload = False
        if crash.runner_damaged and missing is not None:
            dll, function = missing
            runner = f"The runner ({name})" if name else "The runner"
            message = (
                f"The game crashed while starting: Wine could not find {function} in {dll}, "
                f"which the runner provides itself. {runner} or the copies of its files in "
                "this game's prefix look damaged."
            )
            redownload = bool(name and facts.get("runner_recommended"))
            if redownload:
                message += " Download the runner again to replace it."
            elif other_runner:
                default = str(facts.get("runner_default") or "the recommended runner")
                message += (
                    f" It is not the recommended runner ({default}): in this game's settings, "
                    "set Runner to Default · recommended."
                )
            else:
                message += " Open the logs for details."
        else:
            module = crash.module
            message = (
                f"The game crashed inside {module} (Wine) while starting."
                if module else "The game crashed (Wine) while starting."
            )
            message += (
                f" {self._broken_runner_text(facts)}" if notice and name
                else f"{runner_note} Open the logs for details."
            )
        choice = self.show_error(
            "The game crashed",
            message,
            None,  # the launch is still running: Retry would start a second one
            failed=True,
            settings=other_runner and not redownload,
            redownload=redownload,
        )
        if choice == "redownload":
            runner_failures.request_reinstall(name)
            self._append_line(
                f"{name} will be downloaded again at the next launch.", "status"
            )
            if self._busy_op == "launch":
                self.action_requested.emit("stop")

    def _runner_note(self) -> tuple[str, bool]:
        """A sentence naming the runner this launch used, and whether it is not the recommended
        one (then the box points to the game's settings). Empty when the backend did not say."""
        facts = getattr(self, "_launch_runner", None) or {}
        name = str(facts.get("runner") or "")
        if not name:
            return "", False
        if facts.get("runner_recommended"):
            return f" It ran on {name}, the recommended runner.", False
        default = str(facts.get("runner_default") or "the recommended runner")
        return (
            f" It ran on {name}, which is not the recommended runner ({default}). If other "
            "games fail the same way, try the recommended one: in this game's settings, set "
            "Runner to Default · recommended.",
            True,
        )

    def fail(self, message: str, *, quiet: bool = False) -> None:
        """End the busy state after a failure; ``quiet`` writes it to OUTPUT without a box.

        Quiet is for a failure another dialog explains next (the game's terms).
        """
        retry_op = self._busy_op if self._busy_op in _RETRYABLE else None
        self._paused_op = None
        self._busy_op = None
        self._clear_busy_progress()
        self.news_frame.setVisible(self._news_shown)
        self._sync_news_strip()
        self._timer.stop()
        self._hide_qr()
        self._restore_badge()
        self._refresh_actions()
        if quiet:
            self._append_line(message, "error")
            return
        self.show_error("Nadare could not finish", message, retry_op=retry_op, failed=True)

    def cancelled(self) -> None:
        self._paused_op = None
        self._busy_op = None
        self._clear_busy_progress()
        self.news_frame.setVisible(self._news_shown)
        self._sync_news_strip()
        self._timer.stop()
        self._hide_qr()
        self._restore_badge()
        self._refresh_actions()
        self._append_line("cancelled", "status")

    def is_paused(self) -> bool:
        return self._paused_op is not None

    def _can_pause(self) -> bool:
        """Pause only where the downloads really resume from what is already on disk."""
        from ..workers import PAUSABLE

        return self._busy_op in PAUSABLE and can_pause_kind(
            str(self._profile_data.get("backend") or "")
        )

    def set_paused(self, operation: str) -> None:
        """Show that ``operation`` is paused, with RESUME ready on the primary button."""
        self._busy_op = None
        self._clear_busy_progress()
        self.news_frame.setVisible(self._news_shown)
        self._sync_news_strip()
        self._timer.stop()
        self._hide_qr()
        self._restore_badge()
        self._paused_op = operation
        self.step_label.setText(_PAUSED_TEXT)
        self._refresh_actions()
        self._append_line("paused", "status")

    def _restore_badge(self) -> None:
        """Drop the busy pill once an operation ends without a status refresh."""
        self._set_detail(self._status.message if self._status is not None else "")
        if self._status is not None:
            self._set_badge(gamefacts.display_state(self._status), self._status.message)
        else:
            self._set_badge("checking", "")

    def _tick(self) -> None:
        if not self._started_at:
            return
        elapsed = int(time.monotonic() - self._started_at)
        minutes, seconds = divmod(elapsed, 60)
        self.elapsed_label.setText(f"{minutes}:{seconds:02d}")

    # ---- events ------------------------------------------------------------
    def append_event(self, event: Event) -> None:
        kind = event.kind
        data = event.data or {}
        if self._busy_op == "launch" and (
            kind == "game_running"
            or (kind == "step" and _LAUNCHING_STEP.search(event.message or ""))
        ):
            # The game is starting. A bar shown earlier for a runner download has done its job.
            self.progress.setRange(0, 100)
            self.progress.setVisible(False)
        if self._busy_op == "launch" and kind == "game_running":
            self._game_seen = True
            # The last start step is over; the clock beside this line counts on.
            self.step_label.setText(tr("Time since start"))
        if self._busy_op == "launch" and kind == "log":
            self._wine_crash.feed(event.message or "")
            if (
                self._wine_crash.detected
                and not self._game_seen
                and not self._waiting_crash
            ):
                self._waiting_crash = "pending"
                self._waiting_crash_timer().start(_WAITING_CRASH_SETTLE_MS)
        if kind == "log" and self._busy_op in ("repair", "update") and event.message:
            match = _SYNC_SUMMARY.search(event.message)
            if match:
                self._last_sync = (int(match.group(1)), int(match.group(2)))
            receipt = _UPDATE_RECEIPT.search(event.message)
            if receipt:
                self._last_versions = (receipt.group(1), receipt.group(2))
        if self._busy_op is not None and kind in ("step", "done", "error"):
            # A finished step must not linger while the next phase is being prepared. Progress
            # counters stay in the bar below: the header names the phase only (2026-11-20).
            from ..game_view import breakable  # late: game_view imports this module

            # A pack file name must not widen the page (#1703): break points, as the step line has.
            text = (event.message or "") if kind == "step" else ""
            self._operation_detail = breakable(text)
            self._set_detail("")
        if self._busy_op == "launch" and "runner_recommended" in data:
            self._launch_runner = dict(data)
        if self._busy_op == "launch" and "sandbox" in data:
            self._sandbox_active = self._launch_sandboxed = bool(data["sandbox"])
            self._apply_sandbox()
        if kind in ("step", "status", "done", "error"):
            # Only a step that says so can be skipped, and only until the next step or the end.
            self.skip_button.setHidden(not (kind == "step" and (event.data or {}).get("skippable")))
        if kind == "step":
            self._last_step_at = getattr(event, "at", 0.0) or time.monotonic()
            self.step_label.setText(event.message or "")
            data = event.data or {}
            # A step after a finished download is work with no percentage of its own
            # (unpacking, hashing, setting up). A busy bar says "working", not a frozen 100%.
            post_download = self._download_finished
            self._download_finished = False
            if post_download:
                self.progress.setVisible(True)
                self.progress.setRange(0, 0)
            png = data.get("png")
            url = data.get("url")
            if not self._show_qr(png) and url:
                self._show_qr_link(str(url))
            if data.get("qr_state"):
                self._set_qr_state(str(data["qr_state"]))
            if event.progress is not None and not post_download:
                self._set_progress(event.progress)
        elif kind == "progress":
            if (event.data or {}).get("indeterminate"):
                # Busy bar: the phase has no measurable progress (silent installer).
                self.progress.setVisible(True)
                self.progress.setRange(0, 0)
            elif event.progress is not None:
                self._set_progress(event.progress)
            if event.message:
                self.step_label.setText(self._with_speed(event))
            self._download_finished = (
                event.progress is not None and event.progress >= 1.0
            )
        elif kind == "status":
            if event.message:
                self._set_detail(event.message)
        elif kind == "done":
            self._hide_qr()
            self._last_done = event.message or ""
            self._append_line(event.message or "done", "done")
        elif kind == "error":
            self._hide_qr()
            if self._busy_op is None and event.message == self._last_line:
                # A background check (status, news) that fails again with the same words
                # every time would fill OUTPUT with one line per check (b23-rc4 click-through).
                return
            self._set_console_expanded(True)
            self._append_line(event.message, "error")
        else:
            self._append_line(event.message, kind)
        if event.progress is not None and kind not in ("step", "progress"):
            self._set_progress(event.progress)

    def _with_speed(self, event: Event) -> str:
        """The progress text, with the rate after it when the event counts bytes."""
        data = event.data or {}
        done = data.get("done")
        if data.get("stage") not in _RATE_STAGES or not isinstance(done, int | float):
            return event.message
        speed = format_speed(self._speed.update(float(done), time.monotonic()))
        return f"{event.message}  ·  {speed}" if speed else event.message

    def _set_progress(self, value: float) -> None:
        self.progress.setRange(0, 100)  # leave the busy (indeterminate) state
        self.progress.setVisible(True)
        self.progress.setValue(max(0, min(100, int(round(value * 100)))))
        eta = format_eta(self._eta.update(value, time.monotonic()))
        self.progress.setFormat(f"%p%  ·  {eta}" if eta else "%p%")
