# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""How long each game was played (#1952): one session per play, kept in seconds.

A session opens when the game is first seen running and closes when it is seen stopped. Each
probe in between is a heartbeat (``last_seen``), so a session the app never saw end (Nadare
was killed, the power went out) is closed at its last heartbeat by :func:`recover`. The total
is kept apart from the sessions, so trimming old sessions never loses time played.

Nothing here may break a launch: a missing or damaged file reads as no time played, and a
failed write is logged and dropped. A damaged file is renamed aside before a new one is written,
and one that cannot be read right now is left as it is (#2653).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import atomicfile, paths
from .config import valid_profile_name
from .exitcode import crash_signal

log = logging.getLogger(__name__)

#: Sessions kept per game; older ones are dropped (their time stays in the total).
MAX_SESSIONS = 200
#: A heartbeat older than this means nobody is watching the session any more (3 missed probes).
STALE_SECONDS = 120.0
#: Heartbeats closer together than this are not written (the status probe runs every 30 s).
_HEARTBEAT_WRITE_SECONDS = 25.0
#: How often Play's own heartbeat beats while the game runs.
HEARTBEAT_SECONDS = 30.0


def _folder() -> Path:
    return paths.state_dir() / "playtime"


def _lock_path() -> Path:
    return _folder() / ".lock"


#: One writer at a time: Play's heartbeat, the status probe and another Nadare each load, change
#: and save a whole file, and the last save won (an end saved open again; audit 11-30, P07 F5).
_THREAD_LOCK = threading.RLock()
_depth = threading.local()


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """Hold the playtime lock: re-entrant in a thread; the ``flock`` is taken once, outermost."""
    with _THREAD_LOCK:
        depth = getattr(_depth, "n", 0)
        _depth.n = depth + 1
        fd = -1
        try:
            if depth == 0:
                try:
                    _folder().mkdir(parents=True, exist_ok=True)
                    fd = os.open(_lock_path(), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except OSError as exc:  # an unwritable folder: the save fails and says so
                    log.debug("playtime lock unavailable: %s", exc)
            yield
        finally:
            _depth.n = depth
            if fd >= 0:
                os.close(fd)


def _path(name: str) -> Path:
    if not valid_profile_name(name):
        raise ValueError(f"not a profile name: {name!r}")
    return _folder() / f"{name}.json"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _clean_session(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    start = _number(raw.get("start"))
    if start is None:
        return None
    seen = _number(raw.get("last_seen"))
    end = _number(raw.get("end"))
    status = raw.get("status")
    return {
        "start": start,
        "last_seen": start if seen is None else max(start, seen),
        "end": None if end is None else max(start, end),
        "status": status if isinstance(status, str) else ("open" if end is None else "ended"),
    }


def _keep_aside(path: Path) -> None:
    target = atomicfile.keep_aside(path)
    log.warning("the time played in %s could not be read; kept as %s", path, target.name)


def _load(name: str, *, to_change: bool = False) -> dict[str, Any]:
    """The record of ``name``. ``to_change``: the caller saves it back, so what is on disk must
    not be lost: a damaged file is renamed aside, and a read error is raised."""
    path = _path(name)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except OSError:
        if to_change:
            raise
        raw = {}
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        if to_change:
            _keep_aside(path)
        raw = {}
    total = _number(raw.get("total"))
    sessions = raw.get("sessions")
    cleaned = [_clean_session(s) for s in sessions] if isinstance(sessions, list) else []
    return {"total": max(0.0, total or 0.0), "sessions": [s for s in cleaned if s is not None]}


def _save(name: str, data: dict[str, Any]) -> None:
    data["sessions"] = data["sessions"][-MAX_SESSIONS:]
    text = json.dumps(data, indent=1, sort_keys=True) + "\n"
    try:
        atomicfile.write(_path(name), text, make_parent=True)
    except OSError as exc:
        log.warning("could not record the time played for %s: %s", name, exc)


def _open_session(data: dict[str, Any]) -> dict[str, Any] | None:
    if data["sessions"] and data["sessions"][-1]["end"] is None:
        return data["sessions"][-1]
    return None


def _close(data: dict[str, Any], session: dict[str, Any], end: float, status: str) -> None:
    session["end"] = max(session["start"], end)
    session["last_seen"] = max(session["last_seen"], session["end"])
    session["status"] = status
    data["total"] += session["end"] - session["start"]


def _watched(session: dict[str, Any], now: float, stale: float = STALE_SECONDS) -> bool:
    """Whether the last heartbeat is recent; one well ahead of ``now`` is not (clock set back)."""
    return -stale < now - session["last_seen"] < stale


def _live_session(data: dict[str, Any], now: float) -> tuple[dict[str, Any] | None, bool]:
    """The open session still being watched, and whether a stale one was closed on the way.

    A heartbeat that stopped means nobody saw the session end: it ends at that heartbeat, so a
    Nadare killed while the game ran never counts the hours it was gone. A clock set back ends
    it the same way, so the time played before the change is kept.
    """
    session = _open_session(data)
    if session is None or _watched(session, now):
        return session, False
    _close(data, session, session["last_seen"], "recovered")
    return None, True


def start(name: str, now: float | None = None) -> None:
    """Open a session for ``name`` unless one is already open."""
    now = time.time() if now is None else now
    with _locked():
        data = _load(name, to_change=True)
        session, _ = _live_session(data, now)
        if session is not None:
            return
        data["sessions"].append({"start": now, "last_seen": now, "end": None, "status": "open"})
        _save(name, data)


def seen(name: str, now: float | None = None) -> None:
    """The game is still running: move the open session's heartbeat (opens one if needed)."""
    now = time.time() if now is None else now
    with _locked():
        data = _load(name, to_change=True)
        session, healed = _live_session(data, now)
        if session is None:
            if healed:
                _save(name, data)
            start(name, now)
            return
        if now - session["last_seen"] < _HEARTBEAT_WRITE_SECONDS:
            return
        session["last_seen"] = now
        _save(name, data)


def end(name: str, now: float | None = None, status: str = "ended") -> None:
    """Close the open session of ``name`` (``status``: ended, crashed); none open is fine."""
    now = time.time() if now is None else now
    with _locked():
        data = _load(name, to_change=True)
        session, healed = _live_session(data, now)
        if session is not None:
            _close(data, session, now, status)
        if session is not None or healed:
            _save(name, data)


def recover(now: float | None = None, stale: float = STALE_SECONDS) -> list[str]:
    """Close every session whose heartbeat stopped; the games whose sessions were closed."""
    now = time.time() if now is None else now
    closed: list[str] = []
    with _locked():
        try:
            files = sorted(_folder().glob("*.json"))
        except OSError:
            return closed
        for path in files:
            name = path.stem
            if not valid_profile_name(name):
                continue
            try:
                data = _load(name, to_change=True)
            except OSError as exc:
                log.warning("could not read the time played for %s: %s", name, exc)
                continue
            session = _open_session(data)
            if session is None or _watched(session, now, stale):
                continue
            _close(data, session, session["last_seen"], "recovered")
            _save(name, data)
            closed.append(name)
        return closed


def sessions(name: str) -> list[dict[str, Any]]:
    """The kept sessions of ``name``, oldest first."""
    return _load(name)["sessions"]


def total(name: str, now: float | None = None) -> float:
    """Seconds ``name`` was played, the open session counted up to ``now``."""
    try:
        data = _load(name)
    except ValueError:
        return 0.0
    now = time.time() if now is None else now
    session = _open_session(data)
    if session is None:
        return data["total"]
    # A stale session counts only to its last heartbeat (it is closed there on the next write).
    upto = now if _watched(session, now) else session["last_seen"]
    return data["total"] + max(0.0, upto - session["start"])


def observe(name: str, was_running: bool, running: bool, now: float | None = None) -> None:
    """Feed one status probe: a start opens a session, running beats, a stop closes it.

    Never raises: the time played is a nicety and must not disturb the status refresh.
    """
    try:
        if running:
            (seen if was_running else start)(name, now)
        elif was_running:
            end(name, now)
    except (OSError, ValueError) as exc:
        log.warning("could not record the time played for %r: %s", name, exc)


class _Play:
    """What :func:`session` hands to Play: it reports how the game ended."""

    def __init__(self) -> None:
        self.status = "failed"  # until Play returns an exit code

    def finished(self, exit_code: int) -> None:
        self.status = "crashed" if crash_signal(exit_code) else "ended"


def _quietly(fn, *args: Any, **kwargs: Any) -> None:
    try:
        fn(*args, **kwargs)
    except (OSError, ValueError) as exc:
        log.warning("could not record the time played: %s", exc)


@contextlib.contextmanager
def session(name: str | None) -> Iterator[_Play]:
    """Record one play of ``name`` while the block runs, with a heartbeat of its own.

    The status probe only covers the game on screen, skips a game that is busy (a launch is)
    and stops while the window is hidden, so Play beats for itself. No name records nothing.
    """
    play = _Play()
    if not name:
        yield play
        return
    _quietly(start, name)
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(HEARTBEAT_SECONDS):
            _quietly(seen, name)

    thread = threading.Thread(target=beat, name=f"playtime-{name}", daemon=True)
    thread.start()
    try:
        yield play
    finally:
        stop.set()
        thread.join(timeout=5)
        _quietly(end, name, status=play.status)


def human(seconds: float) -> str:
    """``1 h 12 min`` for a time played; empty when nothing was played."""
    whole = int(seconds)
    if whole <= 0:
        return ""
    if whole < 60:
        return "under a minute"
    hours, minutes = divmod(whole // 60, 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"
