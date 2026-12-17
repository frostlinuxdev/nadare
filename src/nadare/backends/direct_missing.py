# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The check before Play for files a direct install's last sync left and are now gone (#2281).

Split out of :mod:`nadare.backends.direct` to keep that module under its size cap.
"""

from __future__ import annotations

import logging

from ..core.events import Event

log = logging.getLogger("nadare.backends.direct")


class MissingFilesMixin:
    """Names, once before Play, the installed files that are no longer on disk."""

    def _note_missing_files(self) -> list[str]:
        """Say once when files the last finished sync installed are gone (#2281 item 9).

        Local record only, no network, never blocks Play. Sizes are not compared: a
        translation patch or the game's own in-game update changes them on purpose.
        """
        try:
            root = self.install_dir()
            missing = sorted(
                path for path in self._installed_files() if not (root / path).exists()
            )
            missing = self._missing_files_to_name(missing)
        except (OSError, ValueError) as exc:  # bookkeeping must never fail a launch
            log.debug("%s: could not check the installed files: %s", self.display_name, exc)
            return []
        if missing:
            shown = ", ".join(missing[:3]) + (", …" if len(missing) > 3 else "")
            count = "1 game file is" if len(missing) == 1 else f"{len(missing)} game files are"
            summary = f"{self.display_name}: {count} missing ({shown}). "
            message = self._missing_notice(missing, summary)
            self.info(message, missing=len(missing))
            self.ctx.emit(Event("status", message))
        return missing

    def _missing_notice(self, missing: list[str], summary: str) -> str:
        return summary + "If the game does not start or stops loading, run Check game files."

    def _missing_files_to_name(self, missing: list[str]) -> list[str]:
        """The missing files worth naming before Play; a game that patches itself drops its own."""
        return missing
