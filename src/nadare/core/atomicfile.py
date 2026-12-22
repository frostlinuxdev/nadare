# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Replace a small file atomically: a private temp file beside it, fsync, then rename (#1455).

One writer for Nadare's small files (registry files, configs, caches, journals). The copies it
replaces disagreed on the things that matter: whether the data reaches the disk before the new
name points at it (the Wine registry writers did not, so a crash could leave an empty
``user.reg``), whether a failed write leaves its temp file behind, and whether a symlinked
config stays a symlink.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import stat
import tempfile
from pathlib import Path

# Common unsupported-lock errors. Lease and operation locks have extra fallbacks.
FLOCK_UNSUPPORTED = frozenset({errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP})


def refuse_links(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> None:
    """Raise ``OSError`` when a folder between ``root`` and ``path`` is a link (#2598).

    A game can write to its own folder and prefix, so a folder Nadare writes into there may be
    a link it planted. ``root`` itself is the player's choice and may be one. The file at
    ``path`` is not checked: :func:`write` replaces a link there, it never follows it.
    """
    root = Path(root)
    folder = root
    for part in Path(path).relative_to(root).parts[:-1]:
        folder = folder / part
        if folder.is_symlink():
            raise OSError(errno.ELOOP, "refusing to write through a link", os.fspath(folder))


def write(
    path: str | os.PathLike[str],
    data: str | bytes,
    *,
    mode: int | None = None,
    follow_symlink: bool = False,
    sync_dir: bool = False,
    make_parent: bool = False,
    temp_suffix: str = ".tmp",
) -> None:
    """Replace ``path`` with ``data``; on any failure the old file is untouched.

    Text is written as UTF-8 with ``surrogateescape`` (a registry file read the same way
    round-trips byte for byte) and no newline translation. ``mode`` is the new file's
    permissions; ``None`` keeps an existing file's, and a new file is private (0600).
    ``follow_symlink`` replaces the file a symlink points at (a dotfiles-managed config stays a
    link); otherwise the link itself is replaced. ``sync_dir`` also syncs the folder, so the
    rename itself survives a crash.
    """
    target = Path(path)
    if follow_symlink:
        target = Path(os.path.realpath(target))
    if make_parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8", "surrogateescape") if isinstance(data, str) else bytes(data)
    if mode is None:
        try:
            mode = target.stat().st_mode & 0o777
        except OSError:
            mode = 0o600
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=temp_suffix)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    if sync_dir:
        sync_folder(target.parent)


def sync_folder(folder: str | os.PathLike[str]) -> None:
    """Best-effort fsync of a folder, so a rename in it survives a crash."""
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def _libc_syncfs(fd: int) -> int:
    return int(ctypes.CDLL(None, use_errno=True).syncfs(fd))


def sync_filesystem(folder: str | os.PathLike[str]) -> bool:
    """Best-effort flush of everything written to the filesystem holding ``folder`` (#2015).

    One ``syncfs`` call instead of an fsync per file: a big install writes thousands of files,
    and only the filesystem it writes to is flushed, so a slow unrelated drive does not hold
    it up. Returns whether the flush ran.
    """
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return False
    try:
        return _libc_syncfs(fd) == 0
    except (OSError, AttributeError):
        return False
    finally:
        os.close(fd)


#: Largest .reg file read for an edit; a bigger one is refused, never cut short (#2360).
#: Here, not in winereg: the sign-in window ships atomicfile but not winereg.
REG_READ_LIMIT = 1024 * 1024 * 1024

def read_regular_text(
    path: str | os.PathLike[str],
    *,
    max_bytes: int = 1024 * 1024,
    errors: str = "strict",
    whole: bool = False,
) -> str:
    """Read ``path`` without following a symlink or blocking on a FIFO (#2267).

    Raises ``OSError`` when ``path`` is a link, missing, or not a regular file. Reads at
    most ``max_bytes``; with ``whole=True`` a longer file raises ``OSError`` (EFBIG)
    instead, for callers that write the text back (#2360).
    """
    data = read_regular_bytes(path, max_bytes=max_bytes, whole=whole)
    return data.decode("utf-8", errors)


def read_regular_bytes(
    path: str | os.PathLike[str], *, max_bytes: int, whole: bool = True
) -> bytes:
    """Read a bounded regular file without following links or blocking on a pipe."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        handle = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise
    with handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("not a regular file")
        data = handle.read(max_bytes + 1 if whole else max_bytes)
        if whole and len(data) > max_bytes:
            raise OSError(errno.EFBIG, f"larger than {max_bytes} bytes", os.fspath(path))
        return data
