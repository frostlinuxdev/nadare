# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A run lock so one Flatpak instance can see a game started by another.

Every ``flatpak run`` has its own process namespace, so ``/proc`` only shows the
processes of the instance that started them. The instance that launches a game
holds a lock file for the whole launch; another instance sees the lock and knows
the game is running, even though it cannot find the game's processes.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import atomicfile, paths, process, sandbox
from .backends import BackendError

log = logging.getLogger(__name__)

#: Set in the environment of a child process the lock's holder starts itself (CZN's pre-launch
#: updater, #2102): the resolved lock path it may ignore. Its own parent's lock is not another
#: window's game.
HELD_ENV = "NADARE_RUNLOCK_HELD"

#: How long a launch waits for another window's hold on the same game to end: a window that was
#: just asked to stop lets go within its stop sweep (up to 30 s, see :func:`guard`).
BUSY_WAIT = 40.0

#: How long Play waits for the same game to finish closing (or its last Play to end) before it
#: says that the game is already running (#2672).
PLAY_WAIT = 5.0


class Busy(BackendError):
    """Another Nadare window still runs this game (its own ``flatpak run``)."""

    def __init__(self) -> None:
        super().__init__(
            "This game is already running in another Nadare window. Stop it there, "
            "or close that window, then press Play again."
        )


def _lock_path(prefix: str | os.PathLike[str]) -> Path:
    """The lock file for ``prefix``, named by its resolved path.

    Resolving means ``a/../prefix`` and ``prefix`` are the same lock; the hash
    keeps long or odd paths out of the file name.
    """
    resolved = Path(prefix).resolve()
    digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()[:32]
    return paths.state_dir() / "running" / f"{digest}.lock"


def _stop_path(prefix: str | os.PathLike[str]) -> Path:
    return _lock_path(prefix).with_suffix(".stop")


def state_path(prefix: str | os.PathLike[str], suffix: str = ".json") -> Path:
    """A state file beside the run lock for ``prefix`` (e.g. Stop's saved close request)."""
    return _lock_path(prefix).with_suffix(suffix)


def _take(handle: Any, cancel: Any, wait: float | None = None) -> None:
    """Take the lock, waiting at most ``wait`` seconds and never past a cancel (audit 11-30).

    A blocking flock here hung a second Play (a desktop shortcut while the game ran in another
    window) for the whole session, with no message and no way to stop it.
    """
    deadline = time.monotonic() + (BUSY_WAIT if wait is None else wait)
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
        if cancel is not None:
            cancel.raise_if_cancelled()
        if time.monotonic() >= deadline:
            raise Busy()
        time.sleep(0.2)


@contextlib.contextmanager
def hold(prefix: str | os.PathLike[str], *, cancel: Any = None) -> Iterator[None]:
    """Hold the run lock for ``prefix`` while the block runs.

    Raises :class:`Busy` when another process keeps it past :data:`BUSY_WAIT`, and
    :class:`~nadare.core.events.Cancelled` when ``cancel`` fires during that wait.
    """
    path = _lock_path(prefix)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        _take(handle, cancel)
        # A stop request from before this run (its holder was killed before clearing it)
        # must not stop the game that starts now.
        try:
            _stop_path(prefix).unlink()
        except OSError:
            pass
        try:
            yield
        finally:
            # Clear this run's stop request while the lock is still held: one written after the
            # release is for whoever holds the lock next (final round).
            try:
                _stop_path(prefix).unlink()
            except OSError:
                pass
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def one_play(name: str, *, cancel: Any = None) -> Iterator[None]:
    """Hold ``name``'s Play for the whole launch, on every package (#2672).

    Raises :class:`Busy` when another Nadare is starting or running this game. The kernel drops
    the lock with its holder, so a killed Nadare blocks nothing. A state folder that cannot be
    written gives no lock and never stops a game.
    """
    path = paths.state_dir() / "running" / f"play-{name}.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError as exc:
        log.warning("no Play lock for %s: %s", name, exc)
        yield
        return
    with handle:
        # In the Flatpak a Stop from another window may still be sweeping (see BUSY_WAIT).
        _take(handle, cancel, BUSY_WAIT if sandbox.in_flatpak() else PLAY_WAIT)
        yield


def running(prefix: str | os.PathLike[str]) -> bool:
    """True when another open file holds the run lock for ``prefix``."""
    try:
        with _lock_path(prefix).open("rb") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def held_locks() -> list[str]:
    """Every lock someone holds in Nadare's state folder: operation locks of *any* profile
    (another ``--config``, a profile made after this config was read) and Flatpak run locks.

    Deleting the state folder under a held lock lets a second owner take a fresh file while
    the first still runs (#1499), and renaming the data folder takes the files away from the
    one who writes them. A lock that cannot be probed counts as held."""
    held: list[str] = []
    for folder in (paths.state_dir() / process.LOCK_DIR_NAME, paths.state_dir() / "running"):
        try:
            files = sorted(p for p in folder.iterdir() if p.name.endswith(".lock"))
        except FileNotFoundError:
            continue
        except OSError as exc:
            held.append(f"{folder} ({exc})")
            continue
        for path in files:
            if path.is_symlink() or not path.is_file():
                continue
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            except OSError as exc:
                held.append(f"{path.name} ({exc})")
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if not process.flock_unavailable(exc):
                    held.append(path.name)
            finally:
                os.close(fd)  # closing drops a lock this probe took
    return held


def held_env(prefix: str | os.PathLike[str]) -> dict[str, str]:
    """The environment a child of the lock's holder gets, so it does not count that lock (#2102)."""
    return {HELD_ENV: str(_lock_path(prefix))}


def held_by_parent(prefix: str | os.PathLike[str]) -> bool:
    """This process was started by the holder of ``prefix``'s lock, which handed it on (#2102)."""
    return os.environ.get(HELD_ENV) == str(_lock_path(prefix))


def request_stop(prefix: str | os.PathLike[str]) -> bytes:
    """Ask the lock holder to stop. Older holders only check that the file exists."""
    request = os.urandom(16)
    atomicfile.write(_stop_path(prefix), request, make_parent=True)
    return request


def stop_reply(prefix: str | os.PathLike[str], request: bytes) -> bool | None:
    """Ignore a previous launch's reply or a peer that does not send one."""
    try:
        reply = atomicfile.read_regular_bytes(state_path(prefix, ".reply"), max_bytes=17)
    except OSError:
        return None
    if reply[:-1] == request and reply[-1:] in (b"0", b"1"):
        return reply[-1:] == b"1"
    return None


def stop_requested(prefix: str | os.PathLike[str]) -> bool:
    return _stop_path(prefix).exists()


__all__ = [
    "BUSY_WAIT",
    "HELD_ENV",
    "PLAY_WAIT",
    "Busy",
    "guard",
    "held_by_parent",
    "held_env",
    "hold",
    "one_play",
    "request_stop",
    "running",
    "stop_requested",
    "stop_reply",
]


@contextlib.contextmanager
def guard(
    prefix: str | os.PathLike[str], on_stop: Callable[[], object], *, cancel: Any = None
) -> Iterator[None]:
    """Hold the lock for a launch and call ``on_stop`` when another instance asks to stop it."""
    with hold(prefix, cancel=cancel):
        done = threading.Event()

        def watch() -> None:
            answered: bytes | None = None
            while not done.wait(0.2):
                if stop_requested(prefix):
                    try:
                        request = atomicfile.read_regular_bytes(_stop_path(prefix), max_bytes=16)
                    except OSError:
                        request = b""
                    if request == answered:
                        continue
                    # A game that ignored the first Stop gets the next one too.
                    answered = request
                    try:
                        stopped = on_stop()
                    except Exception as exc:  # noqa: BLE001 - keep listening for the next Stop
                        log.warning("the requested stop failed: %s", exc)
                        stopped = False
                    if len(request) == 16 and isinstance(stopped, bool):
                        with contextlib.suppress(OSError):
                            atomicfile.write(
                                state_path(prefix, ".reply"), request + (b"1" if stopped else b"0")
                            )

        thread = threading.Thread(target=watch, daemon=True, name="nadare-runlock")
        thread.start()
        try:
            yield
        finally:
            done.set()
            # A stop that is running sweeps processes for up to 10 s: release the lock only after
            # it, or another window starts the game beside the one being stopped (final round).
            thread.join(timeout=30.0)
