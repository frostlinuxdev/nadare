# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Sleep/idle inhibitors over Qt's D-Bus module, for :mod:`nadare.core.inhibit` (#1948)."""

from __future__ import annotations

import logging
import os

from ..core.inhibit import (
    CALL_TIMEOUT_MS,
    LOGIN1_INTERFACE,
    LOGIN1_MODE,
    LOGIN1_PATH,
    LOGIN1_SERVICE,
    LOGIN1_WHAT,
    LOGIN1_WHAT_SLEEP,
    LOGIN1_WHO,
    PORTAL_FLAG_SUSPEND,
    PORTAL_FLAGS,
    PORTAL_INTERFACE,
    PORTAL_PATH,
    PORTAL_REQUEST_INTERFACE,
    PORTAL_SERVICE,
    InhibitHandle,
    _extract_object_path,
)

log = logging.getLogger("nadare.core.inhibit")


def hold_portal(reason: str, screen: bool = True) -> InhibitHandle | None:
    """Request a suspend (with ``screen``, also idle) inhibitor from the desktop portal."""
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
        flags = PORTAL_FLAGS if screen else PORTAL_FLAG_SUSPEND
        message.setArguments(
            [
                "",
                QDBusArgument(flags, QMetaType.Type.UInt.value),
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


def hold_login1(reason: str, screen: bool = True) -> InhibitHandle | None:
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
        what = LOGIN1_WHAT if screen else LOGIN1_WHAT_SLEEP
        message.setArguments([what, LOGIN1_WHO, reason, LOGIN1_MODE])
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
