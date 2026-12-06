# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The line a launch shows while it waits for the game (#2163).

The wait line used to blame a Steam Linux Runtime download on every launch, even when umu had
just said the runtime was up to date. Now it names the download only when there is one: umu
prints that it is downloading the runtime, or the runtime folder was missing before the
launch (the launch emitted :data:`nadare.core.umu.FIRST_RUNTIME_NOTE`). Otherwise it says how
long the launch has waited, and after a minute with no output from Wine it points at the logs.
"""

from __future__ import annotations

import re

from .events import Emitter, Event
from .umu import FIRST_RUNTIME_NOTE

#: Seconds without a line from the launch before the wait line points at the logs.
SILENT_SECONDS = 60.0

RUNTIME_HINT = (
    "(the first launch through umu downloads the Steam Linux Runtime and can take a few minutes)"
)

#: umu downloading its runtime (``steamrt4``, ``SteamLinuxRuntime_4.tar.xz``), not a Proton.
_DOWNLOADING = re.compile(r"\bdownloading\b.*(steamrt|steam\s*linux\s*runtime)", re.IGNORECASE)
#: umu saying the runtime is already there (``steamrt4 is up to date``).
_UP_TO_DATE = re.compile(r"(steamrt|runtime)\S*\s+is\s+up\s+to\s+date", re.IGNORECASE)


class LaunchWait:
    """What one launch has seen so far, and the wait line that follows from it."""

    def __init__(self, *, runtime_missing: bool = False, now: float | None = None) -> None:
        self.runtime_missing = runtime_missing
        self.downloading = False
        self.started: float | None = now
        self.last_output: float | None = now

    def start(self, now: float) -> None:
        """The launch's child started at ``now``."""
        self.started = self.last_output = now

    def feed(self, line: str, now: float) -> None:
        """A line of the launch's output, read at ``now``."""
        self.last_output = now
        if _UP_TO_DATE.search(line):
            self.downloading = False
            self.runtime_missing = False
        elif _DOWNLOADING.search(line):
            self.downloading = True

    def tap(self, emit: Emitter) -> Emitter:
        """``emit``, noting the launch's own "the runtime is not on disk yet" step on the way."""

        def tapped(event: Event) -> None:
            if event.kind == "step" and event.message == FIRST_RUNTIME_NOTE:
                self.runtime_missing = True
            emit(event)

        return tapped

    def message(self, label: str, now: float) -> str:
        started = now if self.started is None else self.started
        last = started if self.last_output is None else self.last_output
        waited = int(now - started)
        if self.downloading or self.runtime_missing:
            return f"{label}… {waited} s {RUNTIME_HINT}"
        silent = now - last
        if silent >= SILENT_SECONDS:
            return (
                f"Wine has printed nothing for {int(silent)} s; if no window appears, open the logs"
            )
        return f"{label}… {waited} s"


__all__ = ["RUNTIME_HINT", "SILENT_SECONDS", "LaunchWait"]
