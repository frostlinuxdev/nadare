# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Predownload: start, cancel and follow the next version's download (#1273).

Downloads and the game page share the same independent worker (#2583).
"""

from __future__ import annotations

from collections.abc import Iterator

from ...core.events import Event
from ..downloads_page import DownloadRow


class PredownloadMixin:
    """Mixin for :class:`MainWindow`; see the module text."""

    def _predownload_rows(self) -> Iterator[DownloadRow]:
        """Keep a separate row key so a pending update can coexist with an offer (#2583)."""
        for name in self.config.profiles:
            snap = self._snapshots.get(name, {})
            data = getattr(snap.get("status"), "data", None) or {}
            version = str(data.get("predownload_version") or "")
            key = f"predownload:{name}"
            fraction = None
            detail = eta = blocked = ""
            running = name in self._predownload_running
            if running:
                state = "running"
                fraction, detail, eta = self._download_progress.get(key, (None, "", ""))
            elif self.predownloads.is_paused(name) or name in self._auto_predownload_paused():
                state = "paused"
            elif not version:
                continue
            elif data.get("predownload_ready"):
                state = "finished"
                detail = f"{version} ready, installs when it releases"
            else:
                error = snap.get("predownload_error")
                if error and error[0] == version:
                    state, detail = "failed", error[1]
                else:
                    state, detail = "offered", f"{version} available early"
                if self._predownload_blocked(name):
                    blocked = "Wait for the current download"
            title = " ".join(filter(None, (self._game_title(name), version, "(predownload)")))
            yield DownloadRow(
                key, title, "predownload", state, detail, fraction, eta,
                can_pause=running, blocked=blocked,
                art=self._download_covers.get(name, ()), game=self._game_title(name),
                cancel_tip="Stop predownloading. Downloaded files stay on disk.",
            )

    def _predownload_blocked(self, profile: str) -> bool:
        return (
            self.controller.is_paused(profile) or profile in self._download_elsewhere
            or self._busy.get(profile) not in (None, "launch", "stop", "status")
        )

    def _predownload_action(self, profile: str, action: str) -> None:
        if profile not in self.config.profiles:
            return
        if action == "pause":
            self.predownloads.pause(profile)
        elif action == "cancel":
            if profile in self._auto_predownload_paused():
                self._auto_predownload_paused().discard(profile)
                self._auto_failure(profile, "Predownload stopped.")
                self._sync_predownload_line(profile)
                self._refresh_downloads()
            else:
                self.predownloads.cancel(profile)
        else:
            self._start_predownload(profile)

    def _sync_predownload_line(self, profile: str) -> None:
        if profile == self._current_profile:
            self.game.set_predownload_progress(
                self.predownloads.is_busy(profile),
                paused=self.predownloads.is_paused(profile)
                or profile in self._auto_predownload_paused(),
            )

    def _on_predownload_paused(self, profile: str, operation: str) -> None:
        self._auto_predownloading().discard(profile)
        self._sync_predownload_line(profile)
        self._refresh_downloads()

    def _clear_predownload_progress(self, profile: str) -> None:
        key = f"predownload:{profile}"
        self._reset_download_speed(key)
        self._download_eta.pop(key, None)
        self._download_progress.pop(key, None)

    def _start_predownload(self, profile: str | None = None) -> None:
        """Start the predownload on its own controller, never on the one Play uses."""
        profile = profile or self._current_profile
        if not profile:
            return
        if self.controller.is_paused(profile):
            self._show_predownload_error(profile, "Resume or cancel the paused download first.")
            return
        if self._predownload_blocked(profile):
            self._show_predownload_error(
                profile, "Wait for the current operation to finish before predownloading."
            )
            return
        self._auto_predownload_paused().discard(profile)
        if self.predownloads.is_paused(profile):
            started = self.predownloads.resume(profile)
        else:
            started = self.predownloads.start(profile, "predownload")
        if not started:
            self._show_predownload_error(
                profile, "A predownload for this game is already running."
            )

    def _cancel_predownload(self) -> None:
        if self._current_profile:
            self.predownloads.cancel(self._current_profile)

    def _on_predownload_busy(self, profile: str, operation: str, active: bool) -> None:
        if active:
            self._snapshot(profile).pop("predownload_error", None)
            self._predownload_running.add(profile)
        else:
            self._predownload_running.discard(profile)
        if profile == self._current_profile:
            self.game.set_predownload_progress(active)
        if not active:
            self._clear_predownload_progress(profile)
        self._refresh_downloads()

    def _on_predownload_event(self, profile: str, event: object) -> None:
        """Use the Downloads transfer meters without taking over the Play banner."""
        if isinstance(event, Event):
            self._track_download_progress(f"predownload:{profile}", event)
        if (
            profile == self._current_profile
            and getattr(event, "kind", "") == "progress"
            and getattr(event, "progress", None) is not None
        ):
            self.game.set_predownload_progress(True, event.progress)

    def _predownload_idle(self, profile: str) -> None:
        self._predownload_running.discard(profile)
        if profile == self._current_profile:
            self.game.set_predownload_progress(False)

    def _on_predownload_succeeded(self, profile: str, operation: str, code: int) -> None:
        self._predownload_idle(profile)
        if profile in self._auto_predownloading():
            self._auto_done(profile)
        self._auto_predownloading().discard(profile)
        self._auto_predownload_paused().discard(profile)
        if self._auto_exiting():
            return
        # A fresh status is what turns the button into "x.y predownloaded".
        self.controller.start(profile, "status")

    def _on_predownload_failed(self, profile: str, operation: str, message: str) -> None:
        self._predownload_idle(profile)
        snap = self._snapshot(profile)
        data = getattr(snap.get("status"), "data", None) or {}
        snap["predownload_error"] = (data.get("predownload_version"), message)
        self._refresh_downloads()
        if profile in self._auto_predownloading():
            self._auto_predownloading().discard(profile)
            self._auto_predownload_paused().discard(profile)
            self._auto_failure(profile, message)
            return
        self._show_predownload_error(profile, message)

    def _on_predownload_cancelled(self, profile: str, operation: str) -> None:
        self._predownload_idle(profile)
        if profile in self._auto_predownloading():
            self._auto_predownloading().discard(profile)
            if profile in self._auto_predownload_paused():
                self._auto_update_resume_after_play()
            else:
                self._auto_failure(profile, "Predownload stopped.")

        self._sync_predownload_line(profile)
        self._refresh_downloads()

    def _show_predownload_error(self, profile: str, message: str) -> None:
        """The one place a predownload error is shown (tests replace this); offers logs (#2503)."""
        self._warn_with_logs(
            profile, "Predownload", f"{self._game_title(profile)}: {message}"
        )
