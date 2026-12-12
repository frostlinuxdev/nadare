# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-user single-instance guard for the GUI.

The first GUI process listens on a Unix-domain socket named after the user id;
each later process connects, sends ``activate`` and exits so the running window
is raised instead of a second one opening. A later start with ``--profile`` then
sends ``show-profile:<name>`` on a second connection, so the running window shows
that game (#624); an older Nadare refuses that line and still activates. A later start
that the desktop gave a launch token (``XDG_ACTIVATION_TOKEN``) first sends
``activation-token:<token>\n`` so the running window can use it to come forward and end the
launch feedback (#2351); an older Nadare refuses that line too. The CLI
never touches this: only ``nadare gui`` / the menu entry acquire the lock.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

log = logging.getLogger(__name__)

#: How long to wait for a socket connect / write before treating it as stale.
_CONNECT_TIMEOUT_MS = 300

#: The payload a later instance sends to the primary to ask it to activate.
_ACTIVATE_MESSAGE = b"activate"

#: ``show-profile:<name>\n`` asks the primary to show a profile; the newline ends the name.
_PROFILE_PREFIX = b"show-profile:"
_PROFILE_LIMIT = len(_PROFILE_PREFIX) + 256

#: ``activation-token:<token>\n`` passes the desktop's launch token to the primary (#2351).
_TOKEN_PREFIX = b"activation-token:"
_TOKEN_MAX = 255
_TOKEN_LIMIT = len(_TOKEN_PREFIX) + _TOKEN_MAX + 1

#: No valid message is larger than the (partial) profile or token request; refuse past that.
_BUFFER_LIMIT = max(_PROFILE_LIMIT, _TOKEN_LIMIT) + 1


def socket_path(name: str) -> Path:
    """The filesystem name of a local server, absolute or Qt's bare temp name."""
    path = Path(name)
    return path if path.is_absolute() else Path(tempfile.gettempdir()) / name


def _stem() -> str:
    """``nadare`` or ``nadare-unstable``: the unstable build has its own window."""
    from ..core import paths

    return paths.app_name()


def server_name() -> str:
    """The per-user local-server name.

    An absolute socket under ``$XDG_RUNTIME_DIR`` (per-user, mode 0700) is
    preferred so the lock is not world-writable; a bare ``nadare-<uid>`` name
    (which Qt resolves under the shared temp dir) is only used as a fallback
    when no runtime dir is available.
    """
    try:
        uid = os.getuid()
    except AttributeError:  # pragma: no cover - non-POSIX
        uid = 0
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        base = Path(runtime)
        # A stale/misconfigured runtime dir must not stop the GUI opening: only
        # use the absolute socket when the directory is actually usable.
        try:
            usable = base.is_dir() and os.access(base, os.W_OK | os.X_OK)
        except OSError:
            usable = False
        if usable:
            return str(base / f"{_stem()}-{uid}.sock")
    private = _private_socket(uid)
    return private if private is not None else f"{_stem()}-{uid}"


#: A Unix socket path must fit ``sun_path`` (108 bytes on Linux, with its terminating NUL).
_SOCKET_PATH_MAX = 100


def _private_socket(uid: int) -> str | None:
    """A socket in Nadare's own state folder (mode 0700), or ``None`` when that cannot be had.

    Without a runtime dir a bare name lands in the shared temp folder, where another local user
    could create it first and answer our activation (#811).
    """
    from ..core import paths

    folder = paths.state_dir() / "run"
    path = str(folder / f"{_stem()}-{uid}.sock")
    if len(os.fsencode(path)) > _SOCKET_PATH_MAX:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return None
        if stat.S_IMODE(info.st_mode) != 0o700:
            folder.chmod(0o700)
    except (OSError, AttributeError):
        return None
    return path


class SingleInstance(QObject):
    """Own the GUI lock and emit :attr:`activation_requested` for later starts.

    Call :meth:`start`: ``True`` means this process is the primary and must keep
    the object alive for the window's lifetime; ``False`` means another instance
    is running and has been asked to activate itself.
    """

    activation_requested = pyqtSignal()
    #: A later start asked for this profile (already checked to be a valid profile name).
    profile_requested = pyqtSignal(str)
    #: A later start passed on the desktop's launch token (already checked) (#2351).
    activation_token_received = pyqtSignal(str)

    def __init__(
        self,
        name: str | None = None,
        parent: QObject | None = None,
        profile: str | None = None,
        activation_token: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._name = name or server_name()
        #: Sent to a running primary after activating it, when this start has ``--profile``.
        self._profile = profile or ""
        #: Sent to a running primary before activating it, so it can end the launch feedback.
        self._activation_token = activation_token or ""
        self._server: QLocalServer | None = None
        self._connections: list[QLocalSocket] = []
        #: Bytes read per connection so a split ``activate`` payload reassembles.
        self._buffers: dict[QLocalSocket, bytearray] = {}
        #: Why the last :meth:`start` returned ``False`` (``""`` on success).
        self.status = ""

    @property
    def name(self) -> str:
        return self._name

    def start(self) -> bool:
        """Try to become the primary instance. Returns ``False`` if another runs."""
        self.status = ""
        path = socket_path(self._name)
        # Qt can unlink an occupied path while failing an overlong listen. Refuse
        # invalid names and non-socket files before asking Qt to touch the path.
        if len(os.fsencode(path)) > _SOCKET_PATH_MAX:
            self.status = "the single-instance socket path is too long"
            return False
        try:
            occupied = path.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            self.status = f"could not inspect the single-instance socket: {exc}"
            return False
        else:
            if not stat.S_ISSOCK(occupied.st_mode):
                self.status = "the single-instance path is not a socket; it was kept"
                return False
        with self._start_lock() as acquired:
            if not acquired:
                self.status = "another instance is starting"
                return False
            # Before the activate: the primary raises its window with the token (#2351).
            self._send_token()
            if self._ping():
                self.status = "another instance is already running"
                self._send_profile()
                return False
            # Do not unlink the socket up front: another process may have bound it
            # since the ping above. Try to bind; only a provably stale socket (no
            # live server answers a second ping) may be reclaimed.
            server = QLocalServer(self)
            server.newConnection.connect(self._on_new_connection)
            if not server.listen(self._name):
                if self._ping():
                    server.close()
                    self.status = "another instance is already running"
                    self._send_profile()
                    return False
                if not self._remove_stale_socket():
                    server.close()
                    return False
                if not server.listen(self._name):
                    # Never fail silently: a missing window with no message is
                    # indistinguishable from a launcher that does nothing.
                    self.status = f"could not create the single-instance lock {self._name!r}"
                    log.warning(
                        "single-instance lock unavailable at %r: %s",
                        self._name,
                        server.errorString(),
                    )
                    return False
            self._server = server
            return True

    @contextmanager
    def _start_lock(self):
        """Serialise ping, bind and stale-socket reclaim between starting processes."""
        lock_path = socket_path(self._name).with_name(
            socket_path(self._name).name + ".lock"
        )
        fd = -1
        acquired = True
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    acquired = False
                else:
                    # A filesystem without flock still gets the atomic bind attempt.
                    log.warning("file locking is unsupported on %s: %s", lock_path, exc)
        except OSError as exc:
            log.warning("could not lock %s: %s", lock_path, exc)
        try:
            yield acquired
        finally:
            if fd >= 0:
                os.close(fd)

    def _remove_stale_socket(self) -> bool:
        """Remove a stale socket, but never a file, folder, link or FIFO there."""
        path = socket_path(self._name)
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return True
        except OSError as exc:
            self.status = f"could not inspect the single-instance lock {path!r}: {exc}"
            log.warning("could not inspect single-instance lock %r: %s", path, exc)
            return False
        if not stat.S_ISSOCK(mode):
            self.status = (
                f"the single-instance lock path {str(path)!r} is not a socket; leaving it alone"
            )
            log.warning("single-instance lock path %r is not a socket", path)
            return False
        QLocalServer.removeServer(self._name)
        return True

    def close(self) -> None:
        """Stop listening and remove the socket so a fresh start is possible."""
        for connection in self._connections:
            connection.abort()
        self._connections.clear()
        if self._server is not None:
            self._server.close()
            QLocalServer.removeServer(self._name)
            self._server = None

    # ---- internals ---------------------------------------------------------
    def _ping(self) -> bool:
        """Send ``activate`` to a running instance. ``True`` if one answered."""
        return self._send(_ACTIVATE_MESSAGE)

    def _send_profile(self) -> None:
        """Ask the running instance to show ``--profile``'s game (a separate connection)."""
        if self._profile and _profile_name(self._profile.encode("utf-8")) is not None:
            self._send(_PROFILE_PREFIX + self._profile.encode("utf-8") + b"\n")

    def _send_token(self) -> None:
        """Pass this start's launch token to a running instance, if there is one."""
        token = self._activation_token.encode("utf-8", "replace")
        if _token_text(token) is not None:
            self._send(_TOKEN_PREFIX + token + b"\n")

    def _send(self, payload: bytes) -> bool:
        socket = QLocalSocket(self)
        socket.connectToServer(self._name)
        if not socket.waitForConnected(_CONNECT_TIMEOUT_MS):
            return False
        socket.write(payload)
        socket.flush()
        socket.waitForBytesWritten(_CONNECT_TIMEOUT_MS)
        socket.disconnectFromServer()
        socket.deleteLater()
        return True

    def _on_new_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            connection = self._server.nextPendingConnection()
            if connection is None:
                continue
            self._connections.append(connection)
            connection.readyRead.connect(lambda c=connection: self._consume(c))
            connection.disconnected.connect(lambda c=connection: self._drop(c))
            if connection.bytesAvailable():
                # The activation bytes can arrive before readyRead is connected.
                self._consume(connection)

    def _consume(self, connection: QLocalSocket) -> None:
        """Read a connection and activate only for a valid ``activate`` payload.

        Any local process can connect to the socket, so a bare connection (or
        arbitrary bytes) must never raise the window. Bytes are accumulated per
        connection so a payload split across reads (``act`` then ``ivate``) is
        reassembled instead of being dropped.
        """
        buffer = self._buffers.setdefault(connection, bytearray())
        buffer.extend(bytes(connection.readAll()))
        if len(buffer) > _BUFFER_LIMIT:
            # No valid payload reaches this size; a garbage client would otherwise
            # grow the buffer forever (whitespace strips to an empty prefix).
            self._buffers.pop(connection, None)
            connection.disconnectFromServer()
            return
        data = bytes(buffer).strip()
        if data == _ACTIVATE_MESSAGE:
            self._buffers.pop(connection, None)
            connection.disconnectFromServer()
            self.activation_requested.emit()
            return
        raw = bytes(buffer)
        if raw.startswith(_PROFILE_PREFIX) and raw.endswith(b"\n"):
            self._buffers.pop(connection, None)
            connection.disconnectFromServer()
            name = _profile_name(raw[len(_PROFILE_PREFIX) : -1])
            if name is not None:
                self.activation_requested.emit()
                self.profile_requested.emit(name)
            return
        if raw.startswith(_TOKEN_PREFIX) and raw.endswith(b"\n"):
            self._buffers.pop(connection, None)
            connection.disconnectFromServer()
            token = _token_text(raw[len(_TOKEN_PREFIX) : -1])
            if token is not None:
                self.activation_token_received.emit(token)
            return
        if (
            _ACTIVATE_MESSAGE.startswith(data)
            or _PROFILE_PREFIX.startswith(raw)
            or _TOKEN_PREFIX.startswith(raw)
            or (raw.startswith(_PROFILE_PREFIX) and b"\n" not in raw and len(raw) <= _PROFILE_LIMIT)
            or (raw.startswith(_TOKEN_PREFIX) and b"\n" not in raw and len(raw) <= _TOKEN_LIMIT)
        ):
            # A (still empty or partial) prefix: wait for the rest.
            return
        # Anything that can never grow into the message is refused.
        self._buffers.pop(connection, None)
        connection.disconnectFromServer()

    def _drop(self, connection: QLocalSocket) -> None:
        self._buffers.pop(connection, None)
        if connection in self._connections:
            self._connections.remove(connection)
        connection.deleteLater()


def _token_text(raw: bytes) -> str | None:
    """A launch token: 1-255 printable ASCII characters without spaces, else ``None``."""
    if not 0 < len(raw) <= _TOKEN_MAX or any(not 0x21 <= byte <= 0x7E for byte in raw):
        return None
    return raw.decode("ascii")


def _profile_name(raw: bytes) -> str | None:
    """The profile name in a ``show-profile`` request, or ``None`` when it is not a valid one."""
    from ..core.config import valid_profile_name

    try:
        name = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return name if name and valid_profile_name(name) else None


__all__ = ["SingleInstance", "server_name"]
