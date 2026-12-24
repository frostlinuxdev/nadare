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
#: udev's record per block device (``b<major>:<minor>``); the Flatpak shares ``/run/udev``.
UDEV_DATA = Path("/run/udev/data")

#: Mount types that are NTFS whatever the device says (#2544).
_NTFS_TYPES = frozenset({"ntfs", "ntfs3", "fuse.ntfs-3g", "fuse.lowntfs-3g"})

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


def _mount_entries() -> list[tuple[str, str, str]]:
    """``(mount point, file system type, major:minor)`` per mount, or ``[]`` when unreadable."""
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
        found.append((_unescape(fields[4]), rest[0], fields[2]))
    return found


def _mounts() -> list[tuple[str, str]]:
    """``(mount point, file system type)`` for every mount, or ``[]`` when unreadable."""
    return [(point, kind) for point, kind, _dev in _mount_entries()]


def _mount_of(path: str | os.PathLike[str]) -> tuple[str, str] | None:
    """``(file system type, major:minor)`` of the innermost mount holding ``path``."""
    try:
        target = os.path.realpath(os.fspath(path))
    except ValueError:  # a NUL in the path: no file system holds it
        return None
    best: tuple[int, str, str] | None = None
    for point, kind, dev in _mount_entries():
        inside = target == point or point == "/" or target.startswith(point.rstrip("/") + "/")
        if inside and (best is None or len(point) >= best[0]):
            best = (len(point), kind, dev)
    return (best[1], best[2]) if best else None


def fs_type(path: str | os.PathLike[str]) -> str | None:
    """The kernel's name for the file system ``path`` is (or would be) on, or ``None``."""
    found = _mount_of(path)
    return found[0] if found else None


def _udev_fs_type(device: str) -> str | None:
    """``ID_FS_TYPE`` udev recorded for block device ``major:minor``, or ``None``."""
    try:
        text = (UDEV_DATA / f"b{device}").read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    for line in text.splitlines():
        if line.startswith("E:ID_FS_TYPE="):
            return line.partition("=")[2].strip() or None
    return None


def is_ntfs(path: str | os.PathLike[str]) -> bool:
    """Is ``path`` on an NTFS (Windows) drive? (#2544)

    The kernel drivers say so in the mount table. ntfs-3g mounts as plain ``fuseblk``, so
    there the source device's udev record decides; without one (no ``/run/udev``) the answer
    is False and nothing changes.
    """
    found = _mount_of(path)
    if found is None:
        return False
    kind, device = found
    if kind in _NTFS_TYPES:
        return True
    if kind == "fuseblk":
        return _udev_fs_type(device) == "ntfs"
    return False


def _fat_type(path: str | os.PathLike[str], kind: str | None) -> str | None:
    # FUSE can hide exFAT just as it hides NTFS. Require positive identification (#2555).
    if kind == "fuseblk":
        found = _mount_of(path)
        if found is not None:
            kind = _udev_fs_type(found[1])
    return kind if kind in _NO_LINKS else None


def is_windows_format(path: str | os.PathLike[str]) -> bool:
    """Only NTFS, exFAT and FAT qualify for new split installs (#2555)."""
    return is_ntfs(path) or _fat_type(path, fs_type(path)) is not None


#: The biggest file FAT12/16/32 can hold: its size field has 32 bits. exFAT has no such limit.
FAT_MAX_FILE = 2**32 - 1


def max_file_size(path: str | os.PathLike[str]) -> int | None:
    """The biggest file the drive at ``path`` can hold, or ``None`` when no limit matters."""
    fat = _fat_type(path, fs_type(path))
    return FAT_MAX_FILE if fat is not None and _NO_LINKS[fat] == "FAT" else None


def _nearest_existing(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if candidate.is_dir():
            return candidate
    return None


def check_writable(path: str | os.PathLike[str]) -> None:
    """Can Nadare write here or create the missing folders? Never create a test file."""
    folder = Path(os.path.expanduser(path))
    while not folder.exists() and folder.parent != folder:
        if folder.is_symlink():
            raise NotADirectoryError(f"{folder} is a link to a folder that does not exist.")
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


def ntfs_problem(path: str | os.PathLike[str], *, advice: str = PICK_FOLDER) -> str:
    """Why a new Wine prefix does not go on the NTFS drive at ``path`` (#2544)."""
    return (
        f"{os.fspath(path)} is on a Windows (NTFS) drive. Nadare keeps only game files there: "
        f"a Wine prefix on NTFS can break when Windows uses the drive. {advice}"
    )


def prefix_problem(path: str | os.PathLike[str], *, advice: str = PICK_FOLDER) -> str | None:
    """Why ``path`` cannot hold a Wine prefix, in plain words, or ``None``."""
    shown = os.fspath(path)
    kind = fs_type(path)
    fat = _fat_type(path, kind)
    if fat:
        name = _NO_LINKS[fat]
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
