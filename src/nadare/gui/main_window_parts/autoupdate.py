# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Automatic game updates: start, pause for play, resume (#2375).

The rules for when an update may start live in :mod:`nadare.core.autoupdate`; this mixin reads
the window's state for them and drives the controller. Only updates started here are paused when
a game starts: one the player started keeps going, as before.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from functools import cached_property

from ...core import autoupdate, gamefacts
from ...core import backends as core_backends

log = logging.getLogger("nadare.gui.main_window")


@dataclass
class _AutomaticDownloads:
    """Per-window update ownership, pause and retry state (#2322)."""

    updating: set[str] = field(default_factory=set)
    paused: set[str] = field(default_factory=set)
    held_until: dict[str, float] = field(default_factory=dict)
    predownloading: set[str] = field(default_factory=set)
    predownload_paused: set[str] = field(default_factory=set)
    #: What each running automatic download was started for: the operation and its version.
    offers: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: The last offer that ended well, and until when the same offer is not taken again.
    done: dict[str, tuple[tuple[str, str], float]] = field(default_factory=dict)

    def forget(self, profile: str) -> None:
        """Drop everything about a game that was removed or added."""
        for names in (self.updating, self.paused, self.predownloading, self.predownload_paused):
            names.discard(profile)
        for records in (self.held_until, self.offers, self.done):
            records.pop(profile, None)


class AutoUpdateMixin:
    """Mixin for :class:`MainWindow`; see the module text."""

    @cached_property
    def _automatic(self) -> _AutomaticDownloads:
        return _AutomaticDownloads()

    def _auto_updating(self) -> set[str]:
        """Profiles whose running (or paused-for-play) update was started automatically."""
        return self._automatic.updating

    def _auto_paused(self) -> set[str]:
        """Automatic updates paused because a game started."""
        return self._automatic.paused

    def _auto_update_held_until(self) -> dict[str, float]:
        """When each profile may start an automatic update again, after one failed or stopped."""
        return self._automatic.held_until

    def _auto_predownloading(self) -> set[str]:
        return self._automatic.predownloading

    def _auto_predownload_paused(self) -> set[str]:
        return self._automatic.predownload_paused

    def _auto_exiting(self) -> bool:
        return any(
            getattr(self, flag, False)
            for flag in (
                "_closing", "_quit_after_games", "_tray_quitting", "_close_requested_by_signal",
                "_confirming_close",
            )
        )

    def _auto_playing(self) -> bool:
        return bool(
            getattr(self, "_checking_play", False)
            or getattr(self, "_launch_sheet", None)
            or self.controller.launching_profiles()
            or "launch" in getattr(self, "_busy", {}).values()
            or any(
                gamefacts.is_running(self._snapshots.get(p, {}).get("status"))
                for p in self.config.profiles
            )
        )

    def _auto_update_tick(self) -> None:
        """Reuse the tray timer and the shared process scan for shortcut launches (#2375)."""
        if self._auto_exiting():
            return
        profiles = self.config.profiles
        active = self._auto_updating() | self._auto_predownloading()
        if not active and not self._auto_predownload_paused() and not self.config.data.get(
            "check_updates", True
        ):
            return
        self._poll_versions()
        if active or self._auto_predownload_paused() or self._auto_playing():
            self._auto_update_resume_after_play()
            for name in profiles:
                if name in self._auto_updating() or self.controller.is_busy(name):
                    continue
                # With no automatic transfer to pause, only a known running game needs
                # a rapid exit check. Leave other pages on the normal status timer (#2585).
                if not active and not gamefacts.is_running(
                    self._snapshots.get(name, {}).get("status")
                ):
                    continue
                if name not in self._probe_active and name not in self._probe_queue:
                    self._probe_queue.append(name)
            self._pump_probes()

    def _poll_versions(self) -> None:
        """Start at most one eligible game per timer tick, including while hidden."""
        if (self._auto_exiting() or 0 < self._next_version_check - time.time() <= 2
                or not self.config.data.get("check_updates", True)
                or self._checking_play or self._auto_playing()):
            return
        for name in list(self.config.profiles):
            status = self._snapshots.get(name, {}).get("status")
            if (name not in self._auto_updating() and status
                    and status.state in ("installed", "update_available")
                    and not gamefacts.InstallFacts.from_status(status).offers_resume()
                    and self._maybe_start_check_update(name)):
                return

    def _maybe_auto_update(self, profile: str) -> bool:
        """Start ``profile``'s update on its own when its switch is on and nothing holds it."""
        data = self.config.profiles.get(profile) or {}
        if (
            not autoupdate.enabled(data) or self._auto_exiting()
            or profile in self._auto_updating() or profile in self._auto_predownloading()
        ):
            return False
        kind = str(data.get("backend") or "")
        try:
            options = core_backends.get(kind).options
        except Exception:  # noqa: BLE001 - an unknown or broken kind has no switch
            return False
        if not any(option.key == autoupdate.KEY for option in options):
            return False
        if time.monotonic() < self._auto_update_held_until().get(profile, 0.0):
            return False
        status = self._snapshot(profile).get("status")
        state = getattr(status, "state", "")
        details = getattr(status, "data", None) or {}
        predownload = False
        if state == "installed":
            if gamefacts.update_available(status):
                state = "update_available"
            elif details.get("predownload_version") and not details.get("predownload_ready"):
                predownload = True
                state = "update_available"
        needs_confirmation = self._needs_notice(profile) or (
            core_backends.unofficial_notice(kind) and not self._unofficial_accepted()
        )
        reason = autoupdate.hold_reason(
            state=state,
            enabled=autoupdate.enabled(data),
            check_updates=bool(self.config.data.get("check_updates", True)),
            # One the player paused stays paused: it is theirs to resume.
            busy=self.controller.is_busy(profile)
            or getattr(self, "_busy", {}).get(profile) == "remove"
            or bool(self.controller.paused_operation(profile)),
            predownloading=self.predownloads.is_busy(profile)
            or self.predownloads.is_paused(profile),
            playing=self._auto_playing(),
            needs_confirmation=bool(needs_confirmation),
        )
        if reason is not None:
            log.debug("%s: automatic update not started: %s", profile, reason)
            return False
        version = details.get("predownload_version" if predownload else "latest_version")
        offer = ("predownload" if predownload else "update", str(version or ""))
        done, until = self._automatic.done.get(profile, (None, 0.0))
        if offer == done and time.monotonic() < until:
            log.debug("%s: %s %r was already done; not repeated yet", profile, *offer)
            return False
        # Claim before start: the controller can emit signals synchronously.
        owners = self._auto_predownloading() if predownload else self._auto_updating()
        self._snapshot(profile).pop("auto_update_message", None)
        owners.add(profile)
        self._automatic.offers[profile] = offer
        if predownload:
            started = self.predownloads.start(profile, "predownload", "automatic")
        else:
            started = self._start(profile, "update", "automatic", silent=True)
        if not started:
            owners.discard(profile)
            return False
        action = "Predownloading" if predownload else "Updating"
        self._set_side_status(f"{action} {self._game_title(profile)} automatically")
        return True

    def _auto_done(self, profile: str) -> None:
        """An automatic download ended well. If the game still offers the same version, wait.

        Some offers outlive the update that should answer them (files a game still misses, a
        predownload that is not accepted as ready). Without this wait each status check would
        start the same download again.
        """
        offer = self._automatic.offers.pop(profile, None)
        if offer is not None:
            until = time.monotonic() + autoupdate.RETRY_AFTER
            self._automatic.done[profile] = (offer, until)

    def _auto_failure(self, profile: str, message: str) -> None:
        self._auto_update_held_until()[profile] = time.monotonic() + autoupdate.RETRY_AFTER
        line = f"{self._game_title(profile)} · {message}"
        self._snapshot(profile)["auto_update_message"] = line
        log.info("%s", line)
        self._set_side_status(line)

    def _auto_update_pause_for_play(self, launching: str) -> None:
        """A game is starting: pause every automatic update, so it gets the line and the disk."""
        # Predownloads keep their cache on cancellation. The next idle status resumes them.
        for profile in self._auto_predownloading() - self._auto_predownload_paused():
            self._auto_predownload_paused().add(profile)
            self.predownloads.cancel(profile)
        for profile in sorted(self._auto_updating() - {launching}):
            if profile in self._auto_paused():
                continue
            if self.controller.pause(profile):
                self._auto_paused().add(profile)

    def _auto_update_resume_after_play(self) -> None:
        """The last game ended: carry on with the automatic updates paused for it."""
        if self._auto_exiting() or self._auto_playing():
            return
        for profile in self._auto_predownload_paused() - self._auto_predownloading():
            self._auto_predownload_paused().discard(profile)
            self._maybe_auto_update(profile)
        for profile in sorted(self._auto_paused()):
            if self.controller.resume(profile):
                self._auto_paused().discard(profile)
                self._auto_updating().add(profile)

    def _auto_update_ended(self, profile: str, *, ok: bool = True) -> bool:
        """Forget an update that finished; True when it was started automatically.

        One that failed or was stopped is not started again on its own for
        :data:`~nadare.core.autoupdate.RETRY_AFTER`.
        """
        self._auto_paused().discard(profile)
        if profile not in self._auto_updating():
            return False
        self._auto_updating().discard(profile)
        if not ok:
            self._auto_update_held_until()[profile] = time.monotonic() + autoupdate.RETRY_AFTER
        else:
            self._auto_done(profile)
        return True
