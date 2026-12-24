# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""One log per Move (#1352, #2504): from, to, how, and how it ended.

An instant move on the same drive used to leave no trace at all. The log sits with the game's
other run logs (``<logs>/<game-id>/move-<stamp>.log``), so the log viewer and support reports
find it. Writing a log must never break a move: every failure here is swallowed.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from . import paths, runlog


def write(
    profile: str,
    *,
    title: str,
    src: Path,
    dst: Path,
    how: str,
    outcome: str,
    logs: Path | None = None,
    now: datetime | None = None,
) -> Path | None:
    """Write a new move log through :class:`runlog.RunLog` and return its path, or None."""
    try:
        with runlog.RunLog(
            profile,
            "move",
            logs_dir=logs or paths.logs_dir(),
            now=now,
            header_label=title,
        ) as rl:
            rl.write_line(f"from: {src}", important=True, heuristic=False)
            rl.write_line(f"to: {dst}", important=True, heuristic=False)
            if how:
                rl.write_line(f"how: {how}", important=True)
            failed = outcome.lower().startswith("not moved")
            rl.finish(outcome="failed" if failed else "ok", reason=outcome)
            return rl.path
    except (OSError, ValueError):
        return None


def append(path: Path | None, line: str) -> None:
    """Add a later line (the original's removal) to a move log; never raises."""
    if path is None:
        return
    try:
        # Owner-only permissions and masked text, matching run logs (#2502).
        masked = runlog.mask_log_line(line.rstrip("\n"))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(masked + "\n")
    except OSError:
        pass


__all__ = ["append", "write"]
