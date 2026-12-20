# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The GUI half of per-game screenshots (see :mod:`nadare.core.screenshots`).

:class:`ScreenshotService` lives on the GUI thread. ``launchgate.play`` asks it (through the
provider registered in core) to bind a game's key when the game starts and to unbind it when
the game ends. A press reads the active X11 window on a background thread (a Proton game is one,
also on Wayland through XWayland). Only a window that is not X11 goes through the desktop's
Screenshot portal, which is slower and on KDE shows launch feedback per shot. KDE's
kglobalaccel is driven directly over D-Bus; GNOME, Sway and Hyprland run a ``gdbus`` command
that calls the object exported here.
"""

from __future__ import annotations

import itertools
import logging
import os
import queue
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from PyQt6.QtCore import (
    QEventLoop,
    QMetaType,
    QObject,
    QTimer,
    QUrl,
    pyqtClassInfo,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtDBus import QDBus, QDBusArgument, QDBusConnection, QDBusMessage
from PyQt6.QtGui import QImage, QKeySequence
from PyQt6.QtWidgets import QApplication, QFileDialog, QWidget

from ..core import flatpakfs, process, sandbox, screenshotkeys, screenshots, x11capture
from ..core.screenshotkeys import Binder, BindError, X11Grab
from ..core.screenshots import KDE, Combo, Settings

log = logging.getLogger(__name__)

_TIMEOUT_MS = 5000

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
_REQUEST = "org.freedesktop.portal.Request"


def _call(service: str, path: str, interface: str, method: str, *args: Any) -> list[Any] | None:
    """A blocking session-bus call; its reply's arguments, or ``None`` on any error."""
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return None
    message = QDBusMessage.createMethodCall(service, path, interface, method)
    message.setArguments(list(args))
    reply = bus.call(message, QDBus.CallMode.Block, _TIMEOUT_MS)
    if reply.type() != QDBusMessage.MessageType.ReplyMessage:
        log.debug("%s.%s failed: %s %s", interface, method, reply.errorName(), reply.errorMessage())
        return None
    return list(reply.arguments())


def _strings(values: list[str]) -> QDBusArgument:
    return QDBusArgument([str(v) for v in values], QMetaType.Type.QStringList.value)


def _ints(values: list[int]) -> QDBusArgument:
    argument = QDBusArgument()
    argument.beginArray(QMetaType(QMetaType.Type.Int.value))
    for value in values:
        argument.add(int(value), QMetaType.Type.Int.value)
    argument.endArray()
    return argument


def _uint(value: int) -> QDBusArgument:
    return QDBusArgument(int(value), QMetaType.Type.UInt.value)


# ---- portal requests -----------------------------------------------------------------------


def _portal_request(
    interface: str, method: str, args: list[Any], options: dict[str, Any], timeout_ms: int = 120_000
) -> dict[str, Any] | None:
    """Call a portal method and wait (event loop running) for its Response; results or None."""
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return None
    token = "nadare_" + uuid.uuid4().hex[:12]
    sender = bus.baseService().lstrip(":").replace(".", "_")
    handle = f"{PORTAL_PATH}/request/{sender}/{token}"
    outcome: dict[str, Any] = {}
    loop = QEventLoop()

    class _Receiver(QObject):
        @pyqtSlot(QDBusMessage)
        def response(self, message: QDBusMessage) -> None:
            values = message.arguments()
            outcome["code"] = int(values[0]) if values else 2
            outcome["results"] = dict(values[1]) if len(values) > 1 else {}
            loop.quit()

    receiver = _Receiver()
    # Subscribe before calling: a portal can answer before the call returns.
    bus.connect(PORTAL, handle, _REQUEST, "Response", receiver.response)
    try:
        reply = _call(
            PORTAL, PORTAL_PATH, interface, method, *args, {**options, "handle_token": token}
        )
        if reply is None:
            return None
        QTimer.singleShot(timeout_ms, loop.quit)
        if "code" not in outcome:
            loop.exec()
    finally:
        bus.disconnect(PORTAL, handle, _REQUEST, "Response", receiver.response)
    if outcome.get("code") != 0:
        return None
    return outcome.get("results") or {}


def choose_folder(parent: QWidget | None, title: str, start: str = "") -> str | None:
    """A folder the player picks through the file-chooser portal (lasting access in the Flatpak).

    ``None`` when cancelled. Without a portal, Qt's own dialog is used.
    """
    results = _portal_request(
        "org.freedesktop.portal.FileChooser",
        "OpenFile",
        ["", title],
        {"directory": True, "modal": True, "accept_label": "Choose"},
    )
    if results is None and _call(PORTAL, PORTAL_PATH, "org.freedesktop.DBus.Peer", "Ping") is None:
        chosen = QFileDialog.getExistingDirectory(parent, title, start or str(Path.home()))
        return chosen or None
    uris = (results or {}).get("uris") or []
    if not uris:
        return None
    path = QUrl(str(uris[0])).toLocalFile()
    return path or None


def _portal_screenshot() -> Path | None:
    """Ask the desktop for a full-screen screenshot without its picker; the file it wrote."""
    results = _portal_request(
        "org.freedesktop.portal.Screenshot",
        "Screenshot",
        [""],
        {"interactive": False},
        timeout_ms=30_000,
    )
    uri = str((results or {}).get("uri") or "")
    path = QUrl(uri).toLocalFile() if uri else ""
    return Path(path) if path else None


def _remove_portal_file(path: Path) -> None:
    """Delete the portal's copy; in the Flatpak, a read-only document is removed on the host."""
    try:
        path.unlink()
        return
    except OSError:
        pass
    if not sandbox.in_flatpak():
        log.info("screenshot: could not remove the portal's copy %s", path)
        return
    parts = path.parts
    try:
        doc_id = parts[parts.index("doc") + 1]
    except (ValueError, IndexError):
        return
    reply = _call(
        "org.freedesktop.portal.Documents",
        "/org/freedesktop/portal/documents",
        "org.freedesktop.portal.Documents",
        "GetHostPaths",
        _strings([doc_id]),
    )
    host = (reply[0] if reply else {}).get(doc_id)
    if not host:
        return
    host_path = bytes(host).rstrip(b"\0").decode(errors="surrogateescape")
    try:
        subprocess.run(
            ["flatpak-spawn", "--host", "rm", "-f", "--", host_path],
            env=process.child_environ(),
            timeout=10,
            check=False,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        log.info("screenshot: could not remove the portal's copy %s", host_path)


# ---- KDE -----------------------------------------------------------------------------------

_KDE = "org.kde.kglobalaccel"
_KDE_PATH = "/kglobalaccel"
_KDE_IFACE = "org.kde.KGlobalAccel"
_KDE_COMPONENT_IFACE = "org.kde.kglobalaccel.Component"
KDE_COMPONENT = "nadare"
_SET_PRESENT_NO_AUTOLOADING = 2 | 4


def _kde(method: str, *args: Any) -> list[Any] | None:
    return _call(_KDE, _KDE_PATH, _KDE_IFACE, method, *args)


def kde_action(profile: str) -> str:
    return f"screenshot-{profile}"


class KdeBinder(Binder):
    """A kglobalaccel shortcut of Nadare's own; a key another action holds is lent to it."""

    desktop = KDE

    def __init__(self, title: str) -> None:
        super().__init__()
        self._title = title

    def bind(self, combo: Combo, profile: str, command: str) -> None:
        key = QKeySequence(combo.portable())[0].toCombined()
        owner_reply = _kde("action", key)
        if owner_reply is None:
            raise BindError("KDE's shortcut service (kglobalaccel) did not answer.")
        owner = [str(v) for v in (owner_reply[0] if owner_reply else [])]
        action = kde_action(profile)
        if len(owner) >= 2 and owner[:2] != [KDE_COMPONENT, action]:
            keys_reply = _kde("shortcut", _strings(owner))
            keys = [int(k) for k in (keys_reply[0] if keys_reply else [])]
            self._record({"op": "foreign", "action": owner, "keys": keys})
            _kde("setForeignShortcut", _strings(owner), _ints([k for k in keys if k != key]))
            log.info("screenshot key: lent %s from KDE's %s", combo.portable(), owner[3:] or owner)
        ident = _strings([KDE_COMPONENT, action, "Nadare", f"Screenshot: {self._title}"])
        self._record({"op": "own", "component": KDE_COMPONENT, "action": action})
        _kde("doRegister", ident)
        reply = _kde("setShortcut", ident, _ints([key]), _uint(_SET_PRESENT_NO_AUTOLOADING))
        if not reply or key not in [int(k) for k in reply[0]]:
            raise BindError(f"KDE refused {combo.portable()} as a shortcut.")


def _undo_kde(entry: Mapping[str, Any]) -> bool:
    if entry.get("op") == "own":
        return _kde("unregister", str(entry["component"]), str(entry["action"])) is not None
    if entry.get("op") == "foreign":
        return (
            _kde("setForeignShortcut", _strings(list(entry["action"])), _ints(list(entry["keys"])))
            is not None
        )
    return True


screenshotkeys.UNDO[KDE] = _undo_kde


# ---- the service ---------------------------------------------------------------------------


@pyqtClassInfo("D-Bus Interface", screenshotkeys.BUS_INTERFACE)
class _BusObject(QObject):
    def __init__(self, service: ScreenshotService) -> None:
        super().__init__(service)
        self._service = service

    @pyqtSlot(str)
    def Take(self, profile: str) -> None:  # noqa: N802 - D-Bus method name
        self._service.take(profile)


class _Session:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.binder: Binder | None = None
        self.grab: X11Grab | None = None

    def end(self) -> None:
        if self.grab is not None:
            self.grab.stop()
            self.grab = None
        if self.binder is not None:
            self.binder.unbind()
            self.binder = None


class ScreenshotService(QObject):
    """Binds each running game's screenshot key and saves the shots. One per process."""

    _start = pyqtSignal(int, object)  # ticket, Settings
    _stop = pyqtSignal(int)
    _pressed = pyqtSignal(str)  # profile, from the X11 thread
    _portal_wanted = pyqtSignal(object)  # Settings, from the capture thread

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tickets = itertools.count(1)
        self._sessions: dict[int, _Session] = {}
        self._portal_busy = False
        self._capturer = _Capturer(self._portal_wanted.emit)
        self._bus_name = ""
        self._bus_ready: bool | None = None
        self._kde_connected = False
        self._trigger_tool: str | None = None
        self._start.connect(self._on_start)
        self._stop.connect(self._on_stop)
        self._pressed.connect(self.take)
        self._portal_wanted.connect(self._take_with_portal)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    # ---- lifecycle ---------------------------------------------------------------------
    def install(self) -> None:
        """Undo what a crashed run left bound, then serve launches."""
        current = screenshots.desktop()
        if current:
            try:
                screenshotkeys.undo_pending(current)
            except Exception:  # noqa: BLE001 - never stop the GUI from starting
                log.warning("screenshot key: recovery failed", exc_info=True)
        screenshots.register(self.provide)

    def provide(self, settings: Settings) -> screenshots.Handle:
        """Called on the launch's worker thread: bind on the GUI thread, return the release."""
        ticket = next(self._tickets)
        self._start.emit(ticket, settings)
        return screenshots.Handle(lambda: self._stop.emit(ticket))

    def shutdown(self) -> None:
        screenshots.unregister(self.provide)
        for ticket in list(self._sessions):
            self._on_stop(ticket)
        self._capturer.stop()

    def _on_start(self, ticket: int, settings: Settings) -> None:
        session = _Session(settings)
        try:
            self._bind(session)
        except BindError as exc:
            session.end()
            log.warning("screenshot key for %s: %s", settings.profile, exc)
            return
        except Exception:  # noqa: BLE001 - an error in a Qt slot aborts the process
            log.warning("screenshot key for %s could not be bound", settings.profile, exc_info=True)
            session.end()
            return
        self._sessions[ticket] = session
        log.info("screenshot key %s bound for %s", settings.combo.portable(), settings.profile)

    def _on_stop(self, ticket: int) -> None:
        session = self._sessions.pop(ticket, None)
        if session is None:
            return
        try:
            session.end()
        except Exception:  # noqa: BLE001 - an error in a Qt slot aborts the process
            log.warning("screenshot key for %s: release failed", session.settings.profile,
                        exc_info=True)  # fmt: skip
            return
        log.info("screenshot key released for %s", session.settings.profile)

    def _bind(self, session: _Session) -> None:
        settings = session.settings
        current = screenshots.desktop()
        if current not in (KDE, "") and settings.combo.keysym is None:
            raise BindError(
                f"This desktop cannot bind {settings.combo.portable()}: it has no standard key "
                "name. Choose another screenshot key."
            )
        if current == KDE:
            if not self._connect_kde():
                raise BindError("KDE's shortcut service (kglobalaccel) is not reachable.")
            session.binder = KdeBinder(settings.title)
            session.binder.bind(settings.combo, settings.profile, "")
        elif current in screenshotkeys.COMMAND_BINDERS:
            command = self._trigger(settings.profile)
            session.binder = screenshotkeys.COMMAND_BINDERS[current]()
            session.binder.bind(settings.combo, settings.profile, command)
        elif current == screenshots.X11:
            profile = settings.profile
            session.grab = X11Grab(settings.combo, lambda: self._pressed.emit(profile))
            session.grab.start()
        else:
            raise BindError(
                "This desktop has no global shortcuts Nadare can set (for example Steam's Game "
                "Mode). Use the desktop's or Steam's own screenshot key."
            )

    def _connect_kde(self) -> bool:
        if self._kde_connected:
            return True
        bus = QDBusConnection.sessionBus()
        reply = _kde("getComponent", KDE_COMPONENT)
        if reply is None:
            # The component appears with its first registration.
            _kde("doRegister", _strings([KDE_COMPONENT, "_probe", "Nadare", ""]))
            reply = _kde("getComponent", KDE_COMPONENT)
            _kde("unregister", KDE_COMPONENT, "_probe")
        if not reply:
            return False
        path = str(reply[0].path() if hasattr(reply[0], "path") else reply[0])
        self._kde_connected = bus.connect(
            _KDE, path, _KDE_COMPONENT_IFACE, "globalShortcutPressed", self._on_kde_pressed
        )
        return self._kde_connected

    @pyqtSlot(QDBusMessage)
    def _on_kde_pressed(self, message: QDBusMessage) -> None:
        values = message.arguments()
        if len(values) >= 2 and values[0] == KDE_COMPONENT:
            action = str(values[1])
            prefix = kde_action("")
            if action.startswith(prefix):
                self.take(action[len(prefix) :])

    def _trigger(self, profile: str) -> str:
        if not self._export():
            raise BindError("Nadare could not offer its screenshot service on D-Bus.")
        if self._trigger_tool is None:
            self._trigger_tool = (
                "gdbus"
                if sandbox.host_which("gdbus")
                else "dbus-send"
                if sandbox.host_which("dbus-send")
                else ""
            )
        if not self._trigger_tool:
            raise BindError("The desktop has neither gdbus nor dbus-send to run the key.")
        return screenshotkeys.trigger_command(self._bus_name, profile, self._trigger_tool)

    def _export(self) -> bool:
        if self._bus_ready is None:
            bus = QDBusConnection.sessionBus()
            # In the Flatpak only the app's own id may be owned.
            self._bus_name = os.environ.get("FLATPAK_ID") or flatpakfs.APP_ID
            exported = bool(
                bus.isConnected()
                and bus.registerObject(
                    screenshotkeys.BUS_PATH,
                    _BusObject(self),
                    QDBusConnection.RegisterOption.ExportAllSlots,
                )
            )
            if exported and not bus.registerService(self._bus_name):
                # Another Nadare owns the name (the GUI beside a shortcut's launch).
                self._bus_name = bus.baseService()
            self._bus_ready = exported and bool(self._bus_name)
        return self._bus_ready

    # ---- capture -----------------------------------------------------------------------
    @pyqtSlot(str)
    def take(self, profile: str) -> None:
        """Queue a shot of ``profile``'s game; presses are never dropped while one is saved."""
        running = [s for s in self._sessions.values() if s.settings.profile == profile]
        if not running:
            return
        self._capturer.submit(running[-1].settings)

    @pyqtSlot(object)
    def _take_with_portal(self, settings: Settings) -> None:
        """For a window that is not X11 (a native Wayland game): the desktop's portal."""
        if self._portal_busy:
            log.info("screenshot for %s skipped: the portal is still busy", settings.profile)
            return
        self._portal_busy = True
        try:
            source = _portal_screenshot()
            if source is None:
                log.info("screenshot for %s: the portal gave no picture", settings.profile)
                return
            image = QImage(str(source))
            _remove_portal_file(source)
            if image.isNull():
                log.warning("screenshot for %s: the portal's file is unreadable", settings.profile)
                return
            _save(image, settings)
        except Exception:  # noqa: BLE001 - an error in a Qt slot aborts the process
            log.warning("screenshot for %s failed", settings.profile, exc_info=True)
        finally:
            self._portal_busy = False


class _Capturer:
    """One thread that reads the active X11 window for each queued press and saves it."""

    def __init__(self, fallback: Callable[[Settings], None]) -> None:
        self._fallback = fallback
        self._queue: queue.Queue[Settings | None] = queue.Queue(maxsize=32)
        self._thread: threading.Thread | None = None

    def submit(self, settings: Settings) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="screenshots", daemon=True)
            self._thread.start()
        try:
            self._queue.put_nowait(settings)
        except queue.Full:
            log.info("screenshot for %s skipped: too many waiting", settings.profile)

    def stop(self) -> None:
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join(5)
            self._thread = None

    def _run(self) -> None:
        while (settings := self._queue.get()) is not None:
            try:
                frame = x11capture.capture_active_window()
                if frame is None:
                    self._fallback(settings)
                    continue
                image = QImage(frame.data, frame.width, frame.height, frame.stride,
                               QImage.Format.Format_RGB32)  # fmt: skip
                _save(image, settings)
            except Exception:  # noqa: BLE001 - one failed shot must not end the thread
                log.warning("screenshot for %s failed", settings.profile, exc_info=True)


def _save(image: QImage, settings: Settings) -> Path | None:
    folder = settings.folder
    if not folder.is_dir():
        log.warning("screenshot for %s not saved: %s does not exist", settings.profile, folder)
        return None
    try:
        target = screenshots.file_path(folder, settings.title, extension=settings.extension)
    except OSError as exc:  # a drive that dropped out answers EIO
        log.warning("screenshot for %s not saved: %s: %s", settings.profile, folder,
                    exc.strerror or exc)  # fmt: skip
        return None
    quality = screenshots.JPEG_QUALITY if settings.format == screenshots.JPEG else -1
    if not image.save(str(target), settings.format.upper(), quality):
        log.warning("screenshot for %s not saved: could not write %s", settings.profile, target)
        return None
    log.info("screenshot saved: %s", target)
    return target


_service: ScreenshotService | None = None


def install(parent: QObject | None = None) -> ScreenshotService:
    """Create and install this process's screenshot service once."""
    global _service
    if _service is None:
        _service = ScreenshotService(parent)
        _service.install()
    return _service


#: How often :func:`host` lets Qt handle the key presses while the game runs.
_PUMP_SECONDS = 0.05


def host(run: Callable[[], int]) -> int:
    """Return ``run()`` (a ``nadare launch``), serving its screenshot key without a window.

    ``run`` goes to a worker thread; this thread pumps Qt's events (KDE's key presses, the
    portal) and leaves Python room to run its signal handlers, so Ctrl+C still cancels.
    """
    app = QApplication.instance() or QApplication(["nadare"])
    service = install(app)
    outcome: dict[str, Any] = {}
    done = threading.Event()

    def work() -> None:
        try:
            outcome["code"] = run()
        except BaseException as exc:  # noqa: BLE001 - re-raised on this thread below
            outcome["error"] = exc
        finally:
            done.set()

    threading.Thread(target=work, name="launch", daemon=True).start()
    try:
        while not done.wait(_PUMP_SECONDS):
            app.processEvents()
        app.processEvents()  # the release the launch queued as it ended
    finally:
        service.shutdown()
    if "error" in outcome:
        raise outcome["error"]
    return int(outcome["code"])


__all__ = ["ScreenshotService", "choose_folder", "host", "install"]
