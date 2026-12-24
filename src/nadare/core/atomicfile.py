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
import fcntl
import logging
import os
import stat
import tempfile
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

log = logging.getLogger(__name__)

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


@contextlib.contextmanager
def locked(path: str | os.PathLike[str]) -> Iterator[None]:
    """Hold ``path``'s lock over one read, change and :func:`write` of it (#2720).

    A record with entries of several games is replaced whole, so two writers that both read it
    first would drop each other's entry. The lock is a file beside it, because the write swaps
    the record's inode; it serialises threads and processes. Not re-entrant, and nothing slow
    belongs inside. Where it cannot be taken the change goes on without it: in a folder that
    cannot be written the save itself fails and says so.
    """
    lock = Path(path).with_name(Path(path).name + ".lock")
    fd = -1
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        log.debug("no lock on %s: %s", lock, exc)
    try:
        yield
    finally:
        if fd >= 0:
            os.close(fd)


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


#: From this many files on, one flush of the filesystem replaces an fsync for each. Below it the
#: flush costs more: it also waits for everything other programs have written there.
FLUSH_FROM = 8


def _sync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_files(folder: str | os.PathLike[str], files: Sequence[Path]) -> None:
    """Put the contents of ``files``, all below ``folder``, on disk; raises when that fails.

    Many files share one flush of the filesystem: an fsync for each made unpacking many
    small files slow (#2806). Each gets its own fsync where that flush cannot run.
    """
    if len(files) >= FLUSH_FROM and sync_filesystem(folder):
        return
    for path in files:
        _sync_path(path)


def sync_installed(folder: Path, files: Sequence[Path], *, contents: bool = True) -> None:
    """:func:`sync_files` for files renamed into place: their names must survive a crash too,
    so the folders from each file up to ``folder`` are flushed as well (#2806).
    ``contents=False`` when the files were already put on disk before the rename."""
    if len(files) >= FLUSH_FROM and sync_filesystem(folder):
        return
    folders = {folder}
    for path in files:
        if contents:
            _sync_path(path)
        folders.update(up for up in path.parents if up.is_relative_to(folder))
    for up in sorted(folders):
        sync_folder(up)


#: Largest .reg file read for an edit; a bigger one is refused, never cut short (#2360).
#: Here, not in winereg: the sign-in window ships atomicfile but not winereg.
REG_READ_LIMIT = 1024 * 1024 * 1024


def keep_aside(path: Path) -> Path:
    """Rename a damaged record so the next save does not replace it; returns its new path."""
    target = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
    os.rename(path, target)
    return target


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
    return _read_open_file(os.open(path, flags), path, max_bytes=max_bytes, whole=whole)


def read_regular_inside(
    root: str | os.PathLike[str], relative: str, *, max_bytes: int, whole: bool = True
) -> bytes:
    """:func:`read_regular_bytes` for ``relative`` below ``root``, for folders a game can write.

    A link in place of any folder below ``root`` is refused too, so a game cannot make another
    file of the user appear in what is read. ``root`` itself may be a link the user made.
    """
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or ".." in parts:
        raise OSError(errno.EINVAL, "not a path inside the folder", relative)
    folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            below = os.open(part, flags, dir_fd=folder)
            os.close(folder)
            folder = below
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(parts[-1], flags, dir_fd=folder)
    finally:
        os.close(folder)
    return _read_open_file(fd, relative, max_bytes=max_bytes, whole=whole)


def _read_open_file(
    fd: int, path: str | os.PathLike[str], *, max_bytes: int, whole: bool
) -> bytes:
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
