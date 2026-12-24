# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Prevent system suspend while a game runs, downloads or moves, and screen idle while it plays.

The issue is #1948.

Tries the XDG Desktop Portal ``org.freedesktop.portal.Inhibit`` first (works inside a
Flatpak sandbox), falling back to ``org.freedesktop.login1.Manager.Inhibit`` on the system
bus. The D-Bus calls use Qt's own D-Bus module (:mod:`nadare.qtbridge.dbus`, registered at
start-up) so no extra dependency is needed. :func:`hold` never raises: when no service is
available, it logs at debug level and returns a no-op handle.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

from .config import as_bool

log = logging.getLogger(__name__)

PORTAL_SERVICE = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_INTERFACE = "org.freedesktop.portal.Inhibit"
PORTAL_REQUEST_INTERFACE = "org.freedesktop.portal.Request"
#: Portal Inhibit flags: suspend (4) | idle (8).
PORTAL_FLAG_SUSPEND = 4
PORTAL_FLAG_IDLE = 8
PORTAL_FLAGS = PORTAL_FLAG_SUSPEND | PORTAL_FLAG_IDLE

LOGIN1_SERVICE = "org.freedesktop.login1"
LOGIN1_PATH = "/org/freedesktop/login1"
LOGIN1_INTERFACE = "org.freedesktop.login1.Manager"
LOGIN1_WHAT = "sleep:idle"
LOGIN1_WHAT_SLEEP = "sleep"
LOGIN1_WHO = "Nadare"
LOGIN1_MODE = "block"

#: Operations that download a game.
DOWNLOADS = frozenset({"install", "update", "repair", "predownload"})

#: Short block timeout so a hung desktop portal or logind never stalls Play.
CALL_TIMEOUT_MS = 2_000


class InhibitHandle:
    """Active sleep/idle inhibitor with an idempotent, never-raising :meth:`release`."""

    def __init__(
        self,
        release_fn: Callable[[], None] | None = None,
        *,
        backend: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._release_fn = release_fn
        self.backend = backend

    def release(self) -> None:
        """Release the inhibitor; safe to call more than once and never raises."""
        with self._lock:
            fn = self._release_fn
            self._release_fn = None
        if fn is None:
            return
        try:
            fn()
        except Exception:  # noqa: BLE001 - releasing must never break a game exit
            log.debug("could not release sleep/idle inhibitor", exc_info=True)

    def __enter__(self) -> InhibitHandle:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _extract_object_path(value: object) -> str:
    """Return a D-Bus object path string from a reply argument, or ``""``."""
    path_fn = getattr(value, "path", None)
    if callable(path_fn):
        raw = path_fn()
    elif isinstance(value, str):
        raw = value
    else:
        return ""
    return raw if isinstance(raw, str) and raw.startswith("/") else ""


#: Ways to take an inhibitor, tried in order (portal first, then logind). Registered by
#: :func:`nadare.qtbridge.install`; core itself does not import Qt (#2322 architecture 8).
_providers: list[Callable[[str, bool], InhibitHandle | None]] = []


def register(provider: Callable[[str, bool], InhibitHandle | None]) -> None:
    """Try ``provider`` after the ones already registered; registering twice is a no-op."""
    if provider not in _providers:
        _providers.append(provider)


def enabled(config: Any) -> bool:
    """Whether the setting lets Nadare keep the computer awake (default on)."""
    data = getattr(config, "data", None)
    if isinstance(data, Mapping):
        return bool(as_bool(data.get("inhibit_sleep"), True))
    return True


def hold(reason: str = "Playing a game", *, screen: bool = True) -> InhibitHandle:
    """Inhibit system suspend, and screen idle too unless ``screen`` is false, until released."""
    text = str(reason or "Playing a game")
    for provider in list(_providers):
        try:
            handle = provider(text, screen)
        except Exception:  # noqa: BLE001 - inhibiting must never block Play
            log.debug("sleep/idle inhibitor %r failed", provider, exc_info=True)
            continue
        if handle is not None:
            return handle
    log.debug("sleep/idle inhibition unavailable (portal and login1 absent)")
    return InhibitHandle()


def _title(config: Any, name: str) -> str:
    profile = (config.data.get("profiles") or {}).get(name) or {}
    return str(profile.get("title") or name)


def while_downloading(operation: str, config: Any, name: str) -> InhibitHandle:
    """Keep the computer, not its screen, awake while ``operation`` downloads a game.

    Sleep stopped the download until the computer was woken again. For any other operation, or
    with the setting off, the handle does nothing; a game holds its own (``launchgate``).
    """
    if operation not in DOWNLOADS or not enabled(config):
        return InhibitHandle()
    return hold(f"Downloading {_title(config, name)}", screen=False)


def while_moving(config: Any, name: str) -> InhibitHandle:
    """Keep the computer, not its screen, awake while a game or its prefix moves.

    A copy to another disk takes as long as a download, and sleep stops it the same way.
    """
    if not enabled(config):
        return InhibitHandle()
    return hold(f"Moving {_title(config, name)}", screen=False)


__all__ = ["InhibitHandle", "PORTAL_FLAGS", "enabled", "hold", "while_downloading", "while_moving"]
