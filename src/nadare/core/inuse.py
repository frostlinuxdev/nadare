# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Whether a game's files may be moved, deleted or re-pointed right now (#2586).

A backend's status answers another question: what the page shows as Playing. For some games it
leaves out an open publisher launcher and a launch owned by another Flatpak window (#1609,
#1615), and both still write to the prefix. Anything that changes where a game's files are, or
deletes them, asks here.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Literal

from . import gamefacts, runlock
from .backends import Status

Holder = Literal["game", "launcher"]


def _prefix(backend: Any) -> os.PathLike[str] | None:
    """The Wine prefix, or None for a backend without one (a native game)."""
    for name in ("prefix", "_prefix"):
        method = getattr(backend, name, None)
        if callable(method):
            value = method()
            return value if isinstance(value, os.PathLike) else None
    return None


def _holder(backend: Any, status: object) -> Holder | None:
    if gamefacts.is_running(status):
        return "game"
    # A publisher launcher open in the prefix patches it too (#1979).
    launcher_running = getattr(backend, "_launcher_running", None)
    if callable(launcher_running) and launcher_running():
        return "launcher"
    # A launch in another Flatpak window: its processes are invisible, its run lock is not.
    prefix = _prefix(backend)
    if prefix is not None and runlock.running(prefix):
        return "game"
    return None


def holder(backend: Any) -> Holder | None:
    """What uses the game's files, or None when nothing does.

    Raises whatever a probe raises: the caller must treat "cannot tell" as in use.
    """
    return _holder(backend, backend.status())


def played_elsewhere(backend: Any) -> bool:
    """Another Nadare window runs this game; a child of that launch is part of it (#2102)."""
    prefix = _prefix(backend)
    return (
        prefix is not None and not runlock.held_by_parent(prefix) and runlock.running(prefix)
    )


def status(backend: Any) -> Status:
    """The backend's status, with ``running`` also set while anything uses the game's files."""
    result = backend.status()
    if _holder(backend, result) is None or gamefacts.is_running(result):
        return result
    return replace(result, running=True)
