# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""No Install/Update/Repair while a publisher launcher patches the same files (audit 11-30).

Strinova's launcher and Perfect World's (NTE, ToF) update the game folder in place. Their
processes are not ``game_process_names``: they do not make the game "Playing" (#1609). They only
stop Nadare from writing the files at the same time.
"""

from __future__ import annotations

from ..core.backends import BackendError
from . import winegame
from .wine import ProcessQuery


class PublisherLauncherGuard:
    """Mixin for a :class:`~nadare.backends.direct.DirectBackend` whose launcher patches."""

    #: The publisher launcher and the patchers it runs.
    launcher_process_names: tuple[str, ...] = ()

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
