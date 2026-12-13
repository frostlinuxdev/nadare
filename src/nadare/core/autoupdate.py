# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Automatic game updates in the background (#2375, step 1).

A per-game switch, off by default, on the games Nadare downloads itself. When a status shows an
update, the window starts it on its own, unless :func:`hold_reason` names something in the way.
The window pauses these updates while a game runs and resumes them when the last game ends.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .backends import Option

KEY = "auto_update"

OPTION = Option(
    KEY,
    "Update automatically",
    "bool",
    "When an update is out, download it in the background while Nadare is open. It never "
    "starts while a game is running, and it pauses when you start one.",
    default=False,
)


#: After an automatic update failed or was stopped, wait this long (seconds) before starting it
#: again on its own: a full disk or a Stop must not turn into a retry at every status refresh.
RETRY_AFTER = 6 * 60 * 60


def enabled(data: Mapping[str, Any]) -> bool:
    """Whether the profile turned the switch on (top level, or ``extra`` like any option)."""
    if KEY in data:
        return data[KEY] is True
    extra = data.get("extra")
    return isinstance(extra, Mapping) and extra.get(KEY) is True


def hold_reason(
    *,
    state: str,
    enabled: bool,
    check_updates: bool,
    busy: bool,
    predownloading: bool,
    playing: bool,
    needs_confirmation: bool,
) -> str | None:
    """Why an automatic update must not start now, or ``None`` when it may."""
    if not enabled or not check_updates:
        return "switched off"
    if state != "update_available":
        return "no update to fetch"
    if busy or predownloading:
        return "busy with another task"
    if playing:
        return "a game is playing"
    if needs_confirmation:
        return "it has a question to ask first"
    return None
