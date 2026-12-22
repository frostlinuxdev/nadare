# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Which of Nadare's runners is in use right now, on every package.

A runner that no game's settings name any more can still run a game that was started before the
runner update. Its processes show that, except in the Flatpak, where every window has its own
process namespace. So whoever starts a child process on a runner holds a shared lock on it, and
deleting a runner needs that lock alone. The kernel drops a lock with its holder.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import logging
import os
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

from . import paths

log = logging.getLogger(__name__)

#: Folder of the lock files in Nadare's state folder.
FOLDER = "runner-use"


def _lock_path(name: str) -> Path:
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()[:32]
    return paths.state_dir() / FOLDER / f"{digest}.lock"


def _roots() -> set[str]:
    folder = paths.runners_dir()
    return {str(folder), os.path.realpath(folder)}


def _entry(value: object, roots: set[str]) -> str | None:
    """The name of the entry of the runners folder that the path ``value`` lies in."""
    text = os.fspath(value) if isinstance(value, os.PathLike) else value
    if not isinstance(text, str):
        return None
    for root in roots:
        if text.startswith(root + os.sep):
            name = text[len(root) + 1 :].split(os.sep, 1)[0]
            return None if name in ("", ".", "..") else name
    return None


def _names(values: Iterable[object]) -> list[str]:
    """The entries of the runners folder that ``values`` use, a link and its target both."""
    roots = _roots()
    found: set[str] = set()
    for value in values:
        name = _entry(value, roots)
        if name is None:
            continue
        found.add(name)
        target = Path(os.path.realpath(paths.runners_dir() / name))
        if str(target.parent) in roots:
            found.add(target.name)
    return sorted(found)


def _open(name: str) -> int:
    path = _lock_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)


@contextlib.contextmanager
def hold(args: Iterable[object], env: Mapping[str, str] | None) -> Iterator[None]:
    """Hold the runners that the command ``args`` with ``env`` uses, for the whole block.

    Waits for a deletion in progress. A lock that cannot be taken never stops a game.
    """
    held: list[int] = []
    try:
        for name in _names([*args, (env or {}).get("PROTONPATH")]):
            try:
                fd = _open(name)
                held.append(fd)
                fcntl.flock(fd, fcntl.LOCK_SH)
            except OSError as exc:
                log.warning("no lock on the runner %s: %s", name, exc)
        yield
    finally:
        for fd in held:
            os.close(fd)


def _visible(name: str) -> bool:
    from . import process

    return any(name in _names(record.argv) for record in process.ProcessScanRound().records())


@contextlib.contextmanager
def alone(path: Path) -> Iterator[bool]:
    """Whether nothing uses the runner ``path``; when so, nothing can start on it in the block."""
    name = _entry(path, _roots()) or Path(path).name
    try:
        fd = _open(name)
    except OSError as exc:
        log.warning("no lock on the runner %s: %s", name, exc)
        yield not _visible(name)
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                yield False
                return
            log.warning("no lock on the runner %s: %s", name, exc)
        yield not _visible(name)
    finally:
        os.close(fd)


def in_use(path: Path) -> bool:
    """A game or a tool uses the runner ``path`` now."""
    with alone(path) as free:
        return not free


__all__ = ["FOLDER", "alone", "hold", "in_use"]
