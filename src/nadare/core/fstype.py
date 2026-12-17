# SPDX-License-Identifier: GPL-3.0-or-later
"""Can a folder hold a Wine prefix? (audit 11-30, #2006).

A prefix needs symbolic links (``dosdevices/c:`` -> ``../drive_c``) and ``:`` in names. FAT and
exFAT have neither: on a USB stick or SD card ``wineboot`` leaves ``dosdevices/`` empty, every
write to C:\\ fails and the first run hangs. The file system comes from the mount table, which
also holds inside the Flatpak (a bind mount keeps its type); a symlink probe catches the rest
(exFAT or NTFS through FUSE, network shares).
"""

from __future__ import annotations

import errno
import os
import secrets
from pathlib import Path

MOUNTINFO = Path("/proc/self/mountinfo")

#: File systems without symbolic links, by the kernel's name for them.
_NO_LINKS = {"vfat": "FAT", "msdos": "FAT", "fat": "FAT", "exfat": "exFAT"}

#: Local Linux file systems that always hold symbolic links: no probe there, so adding a
#: library writes nothing in the user's folder (#1293). FUSE, network and unknown ones are probed.
_HAS_LINKS = frozenset(
    {
        "ext2",
        "ext3",
        "ext4",
        "btrfs",
        "xfs",
        "f2fs",
        "zfs",
        "bcachefs",
        "jfs",
        "reiserfs",
        "nilfs2",
        "tmpfs",
        "overlay",
    }
)

#: errno values that mean "this file system has no symbolic links" (not "you may not write").
_LINKLESS_ERRNOS = {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL}


def _unescape(field: str) -> str:
    """Mount points escape space, tab, newline and backslash as ``\\ooo``."""
    out, i = [], 0
    while i < len(field):
        if field[i] == "\\" and i + 3 < len(field) and field[i + 1 : i + 4].isdigit():
            out.append(chr(int(field[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def _mounts() -> list[tuple[str, str]]:
    """``(mount point, file system type)`` for every mount, or ``[]`` when unreadable."""
    try:
        text = MOUNTINFO.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found = []
    for line in text.splitlines():
        head, sep, tail = line.partition(" - ")
        fields = head.split()
        rest = tail.split()
        if not sep or len(fields) < 5 or not rest:
            continue
        found.append((_unescape(fields[4]), rest[0]))
    return found


def fs_type(path: str | os.PathLike[str]) -> str | None:
    """The kernel's name for the file system ``path`` is (or would be) on, or ``None``."""
    target = os.path.realpath(os.fspath(path))
    best: tuple[int, str] | None = None
    for point, kind in _mounts():
        inside = target == point or point == "/" or target.startswith(point.rstrip("/") + "/")
        if inside and (best is None or len(point) >= best[0]):
            best = (len(point), kind)
    return best[1] if best else None


def _nearest_existing(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if candidate.is_dir():
            return candidate
    return None


def check_writable(path: str | os.PathLike[str]) -> None:
    """Can Nadare write here or create the missing folders? Never create a test file."""
    folder = Path(path).expanduser()
    while not folder.exists() and folder.parent != folder:
        folder = folder.parent
    if not folder.is_dir():
        raise NotADirectoryError(f"{folder} is not a folder.")
    if not os.access(folder, os.W_OK | os.X_OK) or os.statvfs(folder).f_flag & os.ST_RDONLY:
        raise PermissionError(f"{path} is not writable. Pick a folder you can write to.")


def write_problem(path: str | os.PathLike[str]) -> str | None:
    """A message for the folder picker or download preflight."""
    try:
        check_writable(path)
    except OSError as exc:
        return str(exc)
    return None


def links_work(path: str | os.PathLike[str]) -> bool | None:
    """Whether a symbolic link can be made in ``path`` (or its nearest existing parent).

    ``None`` when it cannot be told: no folder to try in, or not allowed to write there.
    """
    folder = _nearest_existing(Path(os.path.realpath(os.fspath(path))))
    if folder is None:
        return None
    # Named like Wine's ``dosdevices/c:``: drives with Windows name rules allow links but refuse
    # ':' in a name (#2328 follow-up), and a prefix cannot work there either.
    probe = folder / f".nadare-link-probe-{os.getpid()}-{secrets.token_hex(4)}-c:"
    try:
        os.symlink("nadare-link-probe-target", probe)
    except OSError as exc:
        return False if exc.errno in _LINKLESS_ERRNOS else None
    try:
        probe.unlink()
    except OSError:
        pass
    return True


PICK_FOLDER = "Pick a folder on a Linux drive, such as ~/Games."


def prefix_problem(path: str | os.PathLike[str], *, advice: str = PICK_FOLDER) -> str | None:
    """Why ``path`` cannot hold a Wine prefix, in plain words, or ``None``."""
    shown = os.fspath(path)
    kind = fs_type(path)
    if kind in _NO_LINKS:
        name = _NO_LINKS[kind]
        return (
            f"{shown} is on a drive formatted as {name}. A Wine prefix cannot work there "
            f"({name} has no symbolic links). {advice}"
        )
    if kind in _HAS_LINKS:
        return None
    links = links_work(path)
    if links is None:
        return (
            f"Nadare could not test links for {shown}. Check that the drive is writable "
            "and has free space."
        )
    if not links:
        return f"Wine cannot create symbolic links such as “c:” in {shown}. {advice}"
    return None
