# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""No Install/Update/Repair while a publisher launcher patches the same files (audit 11-30).

Strinova's launcher and Perfect World's (NTE, ToF) update the game folder in place. Their
processes are not ``game_process_names``: they do not make the game "Playing" (#1609). They only
stop Nadare from writing the files at the same time.
"""

from __future__ import annotations

import logging

from ..core import directdl, process
from ..core.backends import BackendError
from . import winegame
from .wine import ProcessQuery

log = logging.getLogger(__name__)


class PublisherLauncherGuard:
    """Mixin for a :class:`~nadare.backends.direct.DirectBackend` whose launcher patches."""

    #: The publisher launcher and the patchers it runs.
    launcher_process_names: tuple[str, ...] = ()
    #: The launcher stays open until the player presses its Play (NTE, #2373): while it is
    #: open the game counts as running, so the page offers Stop and ``nadare stop`` reports it.
    launcher_counts_as_running: bool = False

    def status(self):  # type: ignore[no-untyped-def]
        status = super().status()  # type: ignore[misc]
        if (
            self.launcher_counts_as_running
            and status.state == "installed"
            and not status.running
            and self._launcher_running()
        ):
            status.running = True
            status.state = "running"
        return status

    def _launcher_running(self) -> bool:
        return bool(
            winegame.scan_pids(
                ProcessQuery(
                    prefix=str(self.prefix()),  # type: ignore[attr-defined]
                    names=self.launcher_process_names,
                    require_name=True,
                )
            )
        )

    def _refuse_if_running(self, what: str) -> None:
        super()._refuse_if_running(what)  # type: ignore[misc]
        # The launcher patches the same files in place; two writers would corrupt them.
        # Another Flatpak window's launcher is invisible to the scan, but holds the run lock.
        if self._launcher_running() or self._running_elsewhere():  # type: ignore[attr-defined]
            name = self.display_name  # type: ignore[attr-defined]
            raise BackendError(f"Close the {name} launcher before {what}", 8)


class LauncherVersionGuard(PublisherLauncherGuard):
    """Adopt an external patch under the install lock before updating or repairing."""

    def _adopt_after_launcher_exit(self, *, own_operation: bool = False) -> str | None:
        try:
            return self._adopt_launcher_version(own_operation=own_operation)
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never fail a launch
            log.debug("%s: could not read the launcher's version: %s", self.display_name, exc)
            return None

    def _refresh_published_version(self) -> None:
        # A timed Play probe may outlive its caller. Only the page adopts local files.
        if not self.ctx.version_only:
            self._adopt_after_launcher_exit()
        super()._refresh_published_version()

    def repair(self) -> None:
        # A launcher update not yet recorded would let Repair put the older files back.
        self._adopt_after_launcher_exit(own_operation=True)
        super().repair()

    def _launcher_busy(self, *, own_operation: bool = False) -> bool:
        # Update and Repair adopt inside their own operation; only another one counts then.
        return (
            (not own_operation and process.operation_in_progress(self.ctx.name))
            or self._launcher_running()
            or self._running_elsewhere()
        )

    def _adopt_launcher_version(self, *, own_operation: bool = False) -> str | None:
        """Record the version the launcher updated the game to; ``None`` when nothing changed.

        Left alone while the launcher is open (it may still be patching) or a Nadare
        operation runs; the next Play or the launcher's exit reads it again.
        """
        newer = self._launcher_version_ahead()
        if newer is None or self._launcher_busy(own_operation=own_operation):
            return None
        try:
            with directdl.install_lock(self.install_dir()):
                busy = self._launcher_busy(own_operation=own_operation)
                if self._launcher_version_ahead() != newer or busy:
                    return None
                # The published launch arguments belonged to the older version.
                self._write_version_file(newer, self.game_tag)
                try:
                    self._move_latest_forward(newer)
                except OSError as exc:
                    log.debug("%s: published version not moved: %s", self.display_name, exc)
        except directdl.DirectError:
            return None
        except OSError as exc:
            log.debug("%s: could not record the launcher's version: %s", self.display_name, exc)
            return None
        self.info(
            f"{self.display_name}: the publisher's launcher updated the game to {newer}; "
            "Nadare now records that version"
        )
        return newer
