# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The one way into Play, for the GUI and ``nadare launch`` alike (#1451).

Every check that refuses Play before the game starts runs here, in order, and then the
backend's own ``launch``. The checks used to be called by each caller; a new one added to one
caller only would have let the other Play past it. ``tests/test_launchgate_1451.py`` fails when
anything outside the backends starts a game without this module.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any

from . import execmount, flatpakgl, holds, inhibit, nvidiarestart, playtime, runlock, storage
from .backends import BackendError

log = logging.getLogger(__name__)

#: ``nadare launch`` exit code when a maintainer's hold refuses the launch (#805).
HOLD_EXIT = 13


class HoldBlocked(BackendError):
    """A signed hold list says this game must not start."""

    def __init__(self, hold: holds.Hold) -> None:
        self.hold = hold
        lines = [f"This game is blocked by Nadare: {hold.reason}"]
        if hold.link:
            lines.append(hold.link)
        lines.append("Start it anyway from Nadare, or use --ignore-hold.")
        super().__init__("\n".join(lines), HOLD_EXIT)


def check(backend: Any, *, ignore_hold: bool = False) -> None:
    """Raise :class:`~nadare.core.backends.BackendError` when Play must not start."""
    # Missing or unmounted game drive / prefix (#2331).
    storage.guard_launch(backend)
    # The Flatpak's graphics package for this driver (a game would show a black window).
    flatpakgl.guard_launch(backend)
    # An NVIDIA driver updated without a restart (the game would crash at start).
    nvidiarestart.guard_launch(backend)
    # A drive mounted noexec (the game would stop at once with "exit code 5"; #1861).
    execmount.guard_launch(backend)
    # A maintainer's signed hold list (#805). Test doubles without a context skip it.
    context = getattr(backend, "ctx", None)
    if not ignore_hold and context is not None:
        hold = holds.blocking_hold(
            context.config, context.name, str(getattr(backend, "kind", "") or "")
        )
        if hold is not None:
            raise HoldBlocked(hold)


def _refuse_second_copy(backend: Any) -> None:
    """Refuse Play while the game's own processes run: a killed Nadare leaves them (#2672).

    A game that was just stopped gets a moment to go. A backend that cannot name its game's
    processes, or a check that fails, never stops Play.
    """
    try:
        probe = getattr(backend, "game_processes", None)
        running = probe() if callable(probe) else None
    except Exception:  # noqa: BLE001 - an observation, not a reason to refuse a game
        log.debug("no process rule for the second-copy check", exc_info=True)
        return
    if running is None:
        return
    cancel = getattr(getattr(backend, "ctx", None), "cancel", None)
    deadline = time.monotonic() + runlock.PLAY_WAIT
    while True:
        try:
            if not running():
                return
        except Exception:  # noqa: BLE001 - as above
            log.debug("the second-copy check failed", exc_info=True)
            return
        if cancel is not None:
            cancel.raise_if_cancelled()
        if time.monotonic() >= deadline:
            raise BackendError(
                "This game is already running. Stop it first, then press Play again.", 8
            )
        time.sleep(0.2)


def _inhibit_enabled(backend: Any) -> bool:
    """Whether sleep/idle inhibition is enabled for this launch (default on)."""
    context = getattr(backend, "ctx", None)
    return inhibit.enabled(getattr(context, "config", None))


def _inhibit_reason(backend: Any) -> str:
    """Plain reason shown by the desktop power manager while the game runs."""
    context = getattr(backend, "ctx", None)
    profile = getattr(context, "profile", None)
    title = ""
    if isinstance(profile, Mapping):
        title = str(profile.get("title") or "").strip()
    if not title:
        title = str(getattr(backend, "display_name", "") or "").strip()
    if not title and context is not None:
        title = str(getattr(context, "name", "") or "").strip()
    return f"Playing {title}" if title else "Playing a game"


def play(backend: Any, *, ignore_hold: bool = False) -> int:
    """Run every pre-Play check, then the game; returns the game's exit code."""
    check(backend, ignore_hold=ignore_hold)
    context = getattr(backend, "ctx", None)
    name = getattr(context, "name", None)
    if not name:
        return _play(backend)
    with runlock.one_play(name, cancel=getattr(context, "cancel", None)):
        _refuse_second_copy(backend)
        return _play(backend)


def _play(backend: Any) -> int:
    inhibitor = inhibit.hold(_inhibit_reason(backend)) if _inhibit_enabled(backend) else None
    try:
        with playtime.session(getattr(getattr(backend, "ctx", None), "name", None)) as play:
            code = int(backend.launch() or 0)
            play.finished(code)
            return code
    finally:
        if inhibitor is not None:
            inhibitor.release()


__all__ = ["HOLD_EXIT", "HoldBlocked", "check", "play"]
