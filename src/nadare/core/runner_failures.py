# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Small, best-effort memory of startup failures across games (#1733).

Only launch-reported runner names/versions are used. Games are profile ids, never paths.
Failure evidence expires after a day; a notice stays acknowledged until success or a
runner change, subject to the bounded runner history.
"""

from __future__ import annotations

import functools
import json
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from . import atomicfile, paths

_WINDOW = 86400
_MAX_RUNNERS = 32
_MAX_GAMES = 128
_MAX_BYTES = 1024 * 1024


def _file() -> Path:
    return paths.data_dir() / "runner-failures.json"


def _changes[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Run ``func`` under the record's lock: two games can end at the same moment (#2720)."""

    @functools.wraps(func)
    def locked(*args: P.args, **kwargs: P.kwargs) -> R:
        with atomicfile.locked(_file()):
            return func(*args, **kwargs)

    return locked


def _load(path, now: float) -> dict:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return {}
        state = json.loads(raw)
        if not isinstance(state, dict):
            return {}
        clean = {}
        for runner, entry in state.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("games"), dict):
                continue
            updated = entry.get("updated")
            if not isinstance(updated, (int, float)) or not math.isfinite(updated):
                continue
            games = {
                game: stamp
                for game, stamp in entry["games"].items()
                if isinstance(stamp, (int, float)) and now - _WINDOW < stamp <= now
            }
            games = dict(sorted(games.items(), key=lambda item: item[1])[-_MAX_GAMES:])
            noticed = entry.get("noticed") is True
            verify_needed = entry.get("verify_needed") is True
            verified = entry.get("verified") is True
            reinstall = entry.get("reinstall") is True
            if games or noticed or verify_needed or verified or reinstall:
                profiles = entry.get("profiles", list(games))
                if not isinstance(profiles, list) or not all(isinstance(p, str) for p in profiles):
                    profiles = list(games)
                clean[runner] = {
                    "games": games,
                    "noticed": noticed,
                    "updated": updated,
                    "profiles": profiles[-_MAX_GAMES:],
                    "verify_needed": verify_needed,
                    "verified": verified,
                    "reinstall": reinstall,
                }
        return clean
    except (OSError, ValueError, UnicodeError):
        return {}


def _save(path, state: dict) -> None:
    bounded = dict(sorted(state.items(), key=lambda item: item[1]["updated"])[-_MAX_RUNNERS:])
    try:
        atomicfile.write(path, json.dumps(bounded), make_parent=True)
    except OSError:
        pass  # A full/read-only disk must never turn a game exit into an application error.


@_changes
def record_result(
    game: str,
    runner: str,
    outcome: Literal["failure", "success", "neutral"],
    *,
    now: float | None = None,
    wine_crash: bool = False,
) -> bool:
    """Return True once when two distinct games fail on this runner within 24 hours.

    A successful session clears the runner. Seeing a game use another runner clears
    its previous runner's history, allowing a fresh notice if the player returns to it.
    Stops and late crashes are neutral: they are not evidence of a startup failure.
    A startup Wine crash or a multi-game failure also schedules one full integrity check (#2162).
    """
    if not game or not runner:
        return False
    now = time.time() if now is None else now
    path = _file()
    state = _load(path, now)
    for previous in list(state):
        if previous != runner and game in state[previous]["profiles"]:
            del state[previous]
    notice = False
    if outcome == "success":
        state.pop(runner, None)
    elif outcome == "failure":
        entry = state.setdefault(
            runner,
            {
                "games": {},
                "noticed": False,
                "updated": now,
                "profiles": [],
                "verify_needed": False,
                "verified": False,
                "reinstall": False,
            },
        )
        entry["profiles"] = [p for p in entry["profiles"] if p != game][-(_MAX_GAMES - 1) :]
        entry["profiles"].append(game)
        entry["games"][game] = now
        entry["games"] = dict(
            sorted(entry["games"].items(), key=lambda item: item[1])[-_MAX_GAMES:]
        )
        entry["updated"] = now
        notice = len(entry["games"]) >= 2 and not entry["noticed"]
        entry["noticed"] = entry["noticed"] or notice
        if (notice or wine_crash) and not entry.get("verified"):
            entry["verify_needed"] = True
    _save(path, state)
    return notice


def needs_verify(runner: str, *, now: float | None = None) -> bool:
    """True when a startup failure asked for a one-time full file check of ``runner`` (#2162)."""
    if not runner:
        return False
    now = time.time() if now is None else now
    entry = _load(_file(), now).get(runner)
    return bool(entry and entry.get("verify_needed") and not entry.get("verified"))


@_changes
def mark_verified(runner: str, *, now: float | None = None) -> None:
    """Record that the one-time full file check has run for ``runner`` (#2162)."""
    if not runner:
        return
    now = time.time() if now is None else now
    path = _file()
    state = _load(path, now)
    entry = state.get(runner)
    if entry is None:
        return
    entry["verify_needed"] = False
    entry["verified"] = True
    entry["updated"] = now
    _save(path, state)


@_changes
def request_reinstall(runner: str, *, now: float | None = None) -> None:
    """Ask the next launch to download ``runner`` again, even when its files check out.

    A crash on a missing export of a DLL the runner provides itself says the loaded DLLs are
    not the runner's own; the player chose to replace it from the crash box (#2161).
    """
    if not runner:
        return
    now = time.time() if now is None else now
    path = _file()
    state = _load(path, now)
    entry = state.setdefault(
        runner,
        {
            "games": {},
            "noticed": False,
            "updated": now,
            "profiles": [],
            "verify_needed": False,
            "verified": False,
            "reinstall": False,
        },
    )
    entry["reinstall"] = True
    entry["updated"] = now
    _save(path, state)


def reinstall_requested(runner: str, *, now: float | None = None) -> bool:
    """True when the player asked for ``runner`` to be downloaded again (#2161)."""
    if not runner:
        return False
    now = time.time() if now is None else now
    entry = _load(_file(), now).get(runner)
    return bool(entry and entry.get("reinstall"))


@_changes
def clear_runner(runner: str, *, now: float | None = None) -> None:
    """Drop stored failure/verification state for ``runner`` after a fresh install (#2162)."""
    if not runner:
        return
    now = time.time() if now is None else now
    path = _file()
    state = _load(path, now)
    if state.pop(runner, None) is not None:
        _save(path, state)
