# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Prevent screen idle and system suspend while a game runs (#1948).

Tries the XDG Desktop Portal ``org.freedesktop.portal.Inhibit`` first (works inside a
Flatpak sandbox), falling back to ``org.freedesktop.login1.Manager.Inhibit`` on the system
bus. Uses Qt's own D-Bus module so no extra dependency is needed, and never raises: when
neither service is available, :func:`hold` logs at debug level and returns a no-op handle.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable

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
LOGIN1_WHO = "Nadare"
LOGIN1_MODE = "block"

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


def _hold_portal(reason: str) -> InhibitHandle | None:
    """Request an idle+suspend inhibitor via ``org.freedesktop.portal.Inhibit``."""
    try:
        from PyQt6.QtCore import QMetaType
        from PyQt6.QtDBus import QDBus, QDBusArgument, QDBusConnection, QDBusMessage

        bus = QDBusConnection.sessionBus()
        if not bus.isConnected():
            log.debug("session bus not connected; skipping portal inhibit")
            return None
        message = QDBusMessage.createMethodCall(
            PORTAL_SERVICE,
            PORTAL_PATH,
            PORTAL_INTERFACE,
            "Inhibit",
        )
        # Signature (sua{sv}): flags must be uint32, not signed int32.
        message.setArguments(
            [
                "",
                QDBusArgument(PORTAL_FLAGS, QMetaType.Type.UInt.value),
                {"reason": reason},
            ]
        )
        reply = bus.call(message, QDBus.CallMode.Block, CALL_TIMEOUT_MS)
        if (
            reply.type() != QDBusMessage.MessageType.ReplyMessage
            or reply.errorName() != ""
        ):
            log.debug("portal inhibit refused: %s", reply.errorName())
            return None
        args = reply.arguments()
        request_path = _extract_object_path(args[0]) if args else ""
        if not request_path:
            log.debug("portal inhibit returned no request handle")
            return None

        def _close() -> None:
            close_msg = QDBusMessage.createMethodCall(
                PORTAL_SERVICE,
                request_path,
                PORTAL_REQUEST_INTERFACE,
                "Close",
            )
            bus.call(close_msg, QDBus.CallMode.Block, CALL_TIMEOUT_MS)

        return InhibitHandle(_close, backend="portal")
    except Exception:  # noqa: BLE001 - fall back to login1 or no-op
        log.debug("portal inhibit failed", exc_info=True)
        return None


def _hold_login1(reason: str) -> InhibitHandle | None:
    """Fallback: request a block inhibitor fd via ``org.freedesktop.login1.Manager``."""
    try:
        from PyQt6.QtDBus import QDBus, QDBusConnection, QDBusMessage

        bus = QDBusConnection.systemBus()
        if not bus.isConnected():
            log.debug("system bus not connected; skipping login1 inhibit")
            return None
        message = QDBusMessage.createMethodCall(
            LOGIN1_SERVICE,
            LOGIN1_PATH,
            LOGIN1_INTERFACE,
            "Inhibit",
        )
        message.setArguments([LOGIN1_WHAT, LOGIN1_WHO, reason, LOGIN1_MODE])
        reply = bus.call(message, QDBus.CallMode.Block, CALL_TIMEOUT_MS)
        if (
            reply.type() != QDBusMessage.MessageType.ReplyMessage
            or reply.errorName() != ""
        ):
            log.debug("login1 inhibit refused: %s", reply.errorName())
            return None
        args = reply.arguments()
        if not args:
            log.debug("login1 inhibit returned no file descriptor")
            return None
        raw = args[0]
        is_valid = getattr(raw, "isValid", None)
        get_fd = getattr(raw, "fileDescriptor", None)
        if callable(is_valid) and callable(get_fd):
            if not is_valid():
                log.debug("login1 inhibit returned an invalid file descriptor")
                return None
            raw_fd = get_fd()
            if not isinstance(raw_fd, int) or raw_fd < 0:
                log.debug("login1 inhibit returned a negative file descriptor")
                return None
            # os.dup sets O_CLOEXEC (PEP 446) so child game processes do not inherit it,
            # and decouples our fd lifetime from QDBusUnixFileDescriptor's destructor.
            fd = os.dup(raw_fd)
        elif isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            fd = raw
        else:
            log.debug("login1 inhibit returned an unexpected argument: %r", type(raw))
            return None

        return InhibitHandle(lambda: os.close(fd), backend="login1")
    except Exception:  # noqa: BLE001 - inhibiting must never block Play
        log.debug("login1 inhibit failed", exc_info=True)
        return None


def hold(reason: str = "Playing a game") -> InhibitHandle:
    """Inhibit screen idle and system suspend until ``handle.release()`` is called."""
    text = str(reason or "Playing a game")
    handle = _hold_portal(text)
    if handle is not None:
        return handle
    handle = _hold_login1(text)
    if handle is not None:
        return handle
    log.debug("sleep/idle inhibition unavailable (portal and login1 absent)")
    return InhibitHandle()


__all__ = ["InhibitHandle", "PORTAL_FLAGS", "hold"]
