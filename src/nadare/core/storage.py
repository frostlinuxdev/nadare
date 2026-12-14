# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Detect missing or unmounted game drives before Nadare writes or deletes (#2331).

One shared check used by backend ``status()``, pre-action guards (install, repair,
update, launch, prefix setup, external tools, patches), disk-space checks, and removal.
Never imports Qt or backends; safe to run off the GUI thread.
"""

from __future__ import annotations

import dataclasses
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import flatpakfs, paths, playtime
from .backends import BackendError, Status

Reason = Literal["missing_folder", "unmounted_drive", "flatpak_permission"]
PathKind = Literal["install_dir", "prefix", "path"]

#: Kernel mount table (monkeypatched in tests).
MOUNTINFO = Path("/proc/self/mountinfo")
#: Configured filesystem table (monkeypatched in tests; often hidden inside Flatpak).
FSTAB = Path("/etc/fstab")
#: Short TTL for procfs mountinfo reads so rapid status probes stay cheap.
CACHE_TTL = 2.0

#: System mount points ignored when scanning ``/etc/fstab`` for game drives.
_VIRTUAL_MOUNTS = frozenset({"/", "/proc", "/sys", "/dev", "/run", "/tmp", "/boot", "/boot/efi"})
_VIRTUAL_FSTYPES = frozenset(
    {"swap", "proc", "sysfs", "devpts", "devtmpfs", "cgroup", "cgroup2"}
)
#: Profile-data files written only after an install or sync (outside the game folder).
_INSTALL_RECORD_FILES = ("predownload.json", "leftovers.json")
# Profile key a finished direct install writes: {"install_dir": ..., "prefix": ...} (#2331).
INSTALLED_PATHS_KEY = "installed_paths"
#: Profile key: folders the user said they removed when an empty folder could also be a drive
#: that is not connected (#2368). The check does not guess for these paths.
REMOVED_HERE_KEY = "storage_removed_here"
#: Manifest written by Add Game when creating a new library game folder.
# = libraries.MANIFEST_NAME (not imported: libraries imports backends); a test keeps them
# equal (#2358).
_GAME_MANIFEST = "nadare-game.json"


@dataclass(frozen=True)
class StorageProblem:
    """Why a configured game folder or Wine prefix is not available right now."""

    reason: Reason
    path: Path
    kind: PathKind = "path"
    mount_point: Path | None = None
    message: str = ""


_CACHE_LOCK = threading.Lock()
_MOUNTINFO_CACHE: (
    tuple[str, tuple[int, int] | float, frozenset[str] | None, frozenset[str], frozenset[str]]
    | None
) = None
_FSTAB_CACHE: tuple[str, tuple[int, int] | float, frozenset[str]] | None = None


def clear_cache(*, wakes: bool = True) -> None:
    """Drop cached ``mountinfo`` and ``fstab`` parses (used by tests and after remounts).

    ``wakes`` also forgets which automounts recently failed to wake.
    """
    global _MOUNTINFO_CACHE, _FSTAB_CACHE
    with _CACHE_LOCK:
        _MOUNTINFO_CACHE = None
        _FSTAB_CACHE = None
        if wakes:
            _WAKE_FAILED.clear()
            for key in [k for k, t in _WAKE_THREADS.items() if not t.is_alive()]:
                del _WAKE_THREADS[key]


def _unescape(field: str) -> str:
    """Decode octal escapes (``\\040`` etc.) used in ``mountinfo`` and ``fstab``."""
    out: list[str] = []
    i = 0
    while i < len(field):
        digits = field[i + 1 : i + 4]
        if field[i] == "\\" and len(digits) == 3 and all(c in "01234567" for c in digits):
            out.append(chr(int(digits, 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def _normalize(raw: str | os.PathLike[str]) -> Path:
    """Absolute, normalized lexical path without touching the filesystem (safe for autofs)."""
    return Path(os.path.abspath(os.path.expanduser(os.fspath(raw))))


def _parse_mountinfo(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(mounted_points, autofs_only_points)`` from ``/proc/self/mountinfo`` text."""
    mounted, autofs, _binds = _parse_mountinfo_full(text)
    return mounted, autofs


def _is_folder_bind(root: str, point: str, super_options: str) -> bool:
    """Whether a mount shows the same folder of the system disk, so it says nothing of a drive.

    A Flatpak ``--filesystem=`` grant of a host folder on the host's root file system is bound
    at the same path: its root field is the mount point, under the btrfs subvolume or the ostree
    deployment it sits in (``/@/mnt``, ``/ostree/deploy/fedora/var/mnt``). When the host's drive
    for that folder is unplugged, the sandbox shows its empty mount point (#2364). Any other mount
    shows real contents, so a folder on it that is empty was emptied (#2366): a whole btrfs
    subvolume (root equal to ``subvol=``, even when named like its mount point, as Fedora's
    ``/home``), bcachefs subvolumes, CIFS shares mounted from a subfolder and fstab ``bind``
    lines of another folder.
    """
    root = os.path.normpath(root)
    if root == "/":
        return False
    for option in super_options.split(","):
        if option.startswith("subvol="):
            if root == os.path.normpath(_unescape(option[len("subvol=") :])):
                return False
            break
    # ``point`` starts with "/", so a suffix match ends on a path boundary.
    return root.endswith(os.path.normpath(point))


def _parse_mountinfo_full(text: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """``(mounted_points, autofs_only_points, folder_bind_points)`` from mountinfo text."""
    mounted: set[str] = set()
    autofs: set[str] = set()
    binds: set[str] = set()
    for line in text.splitlines():
        head, sep, tail = line.partition(" - ")
        if not sep:
            continue
        fields = head.split()
        rest = tail.split()
        if len(fields) < 5 or not rest:
            continue
        point = os.path.normpath(_unescape(fields[4]))
        fstype = rest[0]
        if fstype == "autofs":
            autofs.add(point)
        else:
            mounted.add(point)
            root = os.path.normpath(_unescape(fields[3]))
            if _is_folder_bind(root, point, rest[2] if len(rest) > 2 else ""):
                binds.add(point)
            else:
                binds.discard(point)  # a later mount over the same point hides the bind
    return frozenset(mounted), frozenset(autofs - mounted), frozenset(binds)


def _parse_fstab(text: str) -> frozenset[str]:
    """Return normalized mount points from ``/etc/fstab`` text, skipping virtual mounts."""
    points: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 3:
            continue
        point = _unescape(parts[1])
        fstype = parts[2]
        if not point.startswith("/") or fstype in _VIRTUAL_FSTYPES:
            continue
        norm = os.path.normpath(point)
        if norm in _VIRTUAL_MOUNTS:
            continue
        points.add(norm)
    return frozenset(points)


def _file_stamp(path: Path) -> tuple[int, int] | None:
    """``(mtime_ns, size)`` for a regular non-empty file, or ``None`` for procfs/unreadable."""
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size > 0:
        return (st.st_mtime_ns, st.st_size)
    return None


def _read_mountinfo() -> tuple[frozenset[str] | None, frozenset[str]]:
    """Read and cache ``(mounted_points, autofs_only_points)``."""
    mounted, autofs, _binds = _read_mountinfo_full()
    return mounted, autofs


def _read_mountinfo_full() -> tuple[frozenset[str] | None, frozenset[str], frozenset[str]]:
    """Read and cache ``(mounted_points, autofs_only_points, folder_bind_points)``."""
    global _MOUNTINFO_CACHE
    key_path = os.fspath(MOUNTINFO)
    stamp = _file_stamp(MOUNTINFO)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _MOUNTINFO_CACHE
        if cached is not None and cached[0] == key_path:
            if stamp is not None and cached[1] == stamp:
                return cached[2], cached[3], cached[4]
            if stamp is None and isinstance(cached[1], float) and now - cached[1] < CACHE_TTL:
                return cached[2], cached[3], cached[4]
    try:
        text = MOUNTINFO.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, frozenset(), frozenset()
    mounted, autofs_only, binds = _parse_mountinfo_full(text)
    token: tuple[int, int] | float = stamp if stamp is not None else now
    with _CACHE_LOCK:
        _MOUNTINFO_CACHE = (key_path, token, mounted, autofs_only, binds)
    return mounted, autofs_only, binds


def _read_fstab() -> frozenset[str]:
    """Read and cache configured mount points from ``/etc/fstab``."""
    global _FSTAB_CACHE
    key_path = os.fspath(FSTAB)
    stamp = _file_stamp(FSTAB)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _FSTAB_CACHE
        if cached is not None and cached[0] == key_path:
            if stamp is not None and cached[1] == stamp:
                return cached[2]
            if stamp is None and isinstance(cached[1], float) and now - cached[1] < CACHE_TTL:
                return cached[2]
    try:
        text = FSTAB.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return frozenset()
    points = _parse_fstab(text)
    token: tuple[int, int] | float = stamp if stamp is not None else now
    with _CACHE_LOCK:
        _FSTAB_CACHE = (key_path, token, points)
    return points


def _is_mounted(point: Path, mounted_points: frozenset[str] | None) -> bool:
    if mounted_points is not None:
        return str(point) in mounted_points
    try:
        return os.path.ismount(point)
    except OSError:
        return False


def _is_empty_dir(path: Path) -> bool:
    """True when ``path`` is a directory with zero entries (reads at most one entry)."""
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def _is_missing_or_empty(path: Path) -> bool:
    """True when ``path`` does not exist or is an empty directory."""
    try:
        exists = path.exists()
    except OSError:
        return True
    if not exists:
        return True
    try:
        if not path.is_dir():
            return False
    except OSError:
        return False
    return _is_empty_dir(path)


def _label(kind: PathKind) -> str:
    if kind == "prefix":
        return "Wine prefix"
    if kind == "install_dir":
        return "Game folder"
    return "Folder"


def _unmounted_message(path: Path, kind: PathKind) -> str:
    return (
        f"{_label(kind)} is not available ({path}): its drive is not mounted. "
        "Mount the drive, then press Refresh."
    )


def _missing_message(path: Path, kind: PathKind) -> str:
    return (
        f"{_label(kind)} is not available ({path}): the folder is missing or empty. If it is on "
        "a drive that is not connected, connect the drive, then press Refresh. If you removed "
        "the game, press Refresh and choose Install again."
    )


def _removed_here(profile: Mapping[str, Any], target: Path) -> bool:
    marks = profile.get(REMOVED_HERE_KEY)
    if not isinstance(marks, list):
        return False
    return any(isinstance(m, str) and m.strip() and _normalize(m) == target for m in marks)


def mark_removed_here(profile: dict[str, Any], path: str | os.PathLike[str]) -> None:
    """Record that the user removed ``path``: an empty folder there is not a lost drive (#2368).

    Only the guessed case (``missing_folder``) honours it; a drive named in fstab or autofs is
    still refused.
    """
    text = str(_normalize(path))
    marks = profile.get(REMOVED_HERE_KEY)
    marks = [m for m in marks if isinstance(m, str)] if isinstance(marks, list) else []
    if text not in marks:
        marks.append(text)
    profile[REMOVED_HERE_KEY] = marks


def _autofs_ancestor(
    target: Path, autofs_only: frozenset[str], mounted: frozenset[str] | None = None
) -> Path | None:
    """Return the deepest unmounted ``autofs`` ancestor of ``target`` without touching disk.

    The walk stops at the first mounted ancestor: under an indirect map (``/net``, ``/misc``)
    the map root stays autofs-only while the share below it is mounted (#2360).
    """
    if not autofs_only:
        return None
    for candidate in (target, *target.parents):
        text = str(candidate)
        if text in autofs_only:
            return candidate
        if mounted and text in mounted:
            return None
    return None


#: How long a status check waits for an automount (x-systemd.automount, autofs) to wake.
AUTOMOUNT_WAKE_SECONDS = 3.0
#: An automount that did not wake is not poked again for this long, so a dead network
#: drive does not stall every refresh.
_WAKE_RETRY_SECONDS = 60.0
_WAKE_FAILED: dict[str, float] = {}
#: The wake thread of each automount, so a lookup stuck on a dead network drive is never
#: joined by a second one (#2362).
_WAKE_THREADS: dict[str, threading.Thread] = {}


def _poke(path: Path) -> None:
    os.stat(path)


def _wake_automount(point: Path, target: Path) -> None:
    """Touch ``target`` so the kernel mounts the automount at ``point`` (#2360).

    b33 never checked, so opening the game folder mounted the drive. A path lookup through
    the mount point wakes it; ``scandir`` is never used. The lookup runs on a daemon thread
    and is waited for at most ``AUTOMOUNT_WAKE_SECONDS``, so a dead drive cannot hang the app.
    """
    key = str(point)
    now = time.monotonic()
    with _CACHE_LOCK:
        failed_at = _WAKE_FAILED.get(key)
        running = _WAKE_THREADS.get(key)
    if failed_at is not None and now - failed_at < _WAKE_RETRY_SECONDS:
        return
    if running is not None and running.is_alive():
        return  # the last lookup is still stuck: do not add another (#2362)

    def run() -> None:
        try:
            _poke(target)
        except OSError:
            pass

    worker = threading.Thread(target=run, name="nadare-automount-wake", daemon=True)
    with _CACHE_LOCK:
        _WAKE_THREADS[key] = worker
    worker.start()
    worker.join(AUTOMOUNT_WAKE_SECONDS)
    with _CACHE_LOCK:
        _WAKE_FAILED[key] = now


def _unmounted_fstab_ancestor(
    target: Path, fstab_points: frozenset[str], mounted_points: frozenset[str] | None
) -> Path | None:
    """Return the deepest ``fstab`` ancestor of ``target`` that is not mounted right now."""
    if not fstab_points:
        return None
    for candidate in (target, *target.parents):
        text = str(candidate)
        if text == "/":
            break
        if text in fstab_points and not _is_mounted(candidate, mounted_points):
            # Bazzite lists /home in fstab but mounts its link target /var/home (#2479).
            if _is_mounted(Path(os.path.realpath(candidate)), mounted_points):
                continue
            return candidate
    return None


def check_path(
    path: str | os.PathLike[str], *, kind: PathKind = "path", for_removal: bool = False
) -> StorageProblem | None:
    """Check one path for Flatpak permission denial or an unmounted mount point.

    Never calls ``os.scandir`` (or ``stat``) on an unmounted ``autofs`` mount point.
    A brand-new empty folder on a mounted drive returns ``None``.
    """
    target = _normalize(path)
    # 1. Inside Flatpak, check sandbox permissions first so an ungranted path is never
    #    misreported as an unmounted drive.
    reason = flatpakfs.unreachable_reason(target)
    if reason is not None:
        return StorageProblem(
            reason="flatpak_permission", path=target, kind=kind, message=reason
        )
    # Nadare creates its cache and data on demand. Keep deletion checks strict (#2479).
    if not for_removal and (_under(target, paths.cache_dir()) or _under(target, paths.data_dir())):
        return None
    # 2. Check unmounted autofs mount points BEFORE touching the filesystem at all.
    mounted_points, autofs_only = _read_mountinfo()
    autofs_mp = _autofs_ancestor(target, autofs_only, mounted_points)
    if autofs_mp is not None:
        asleep = autofs_mp
        _wake_automount(asleep, target)
        clear_cache(wakes=False)
        mounted_points, autofs_only = _read_mountinfo()
        autofs_mp = _autofs_ancestor(target, autofs_only, mounted_points)
        if autofs_mp is None:
            with _CACHE_LOCK:
                _WAKE_FAILED.pop(str(asleep), None)
    if autofs_mp is not None:
        return StorageProblem(
            reason="unmounted_drive",
            path=target,
            kind=kind,
            mount_point=autofs_mp,
            message=_unmounted_message(target, kind),
        )
    # 3. Only a missing or empty folder can be an unmounted fstab drive.
    if not _is_missing_or_empty(target):
        return None
    fstab_points = _read_fstab()
    fstab_mp = _unmounted_fstab_ancestor(target, fstab_points, mounted_points)
    if fstab_mp is not None:
        return StorageProblem(
            reason="unmounted_drive",
            path=target,
            kind=kind,
            mount_point=fstab_mp,
            message=_unmounted_message(target, kind),
        )
    return None


def is_unmounted_mountpoint(path: str | os.PathLike[str]) -> bool:
    """True when ``path`` is at or under an unmounted ``fstab`` or ``autofs`` mount point."""
    problem = check_path(path, for_removal=True)
    return problem is not None and problem.reason == "unmounted_drive"


def _has_playtime(profile_name: str | None) -> bool:
    if not profile_name:
        return False
    try:
        return playtime.total(profile_name) > 0
    except Exception:  # noqa: BLE001 - playtime is advisory evidence only
        return False


def _has_external_record(data_dir: Path | None) -> bool:
    if data_dir is None:
        return False
    for name in _INSTALL_RECORD_FILES:
        try:
            if (data_dir / name).is_file():
                return True
        except OSError:
            continue
    return False


def _has_prior_evidence(
    profile: Mapping[str, Any],
    target: Path,
    kind: PathKind,
    *,
    profile_name: str | None = None,
    data_dir: Path | None = None,
) -> bool:
    """Whether there is evidence Nadare previously installed or set up ``target``."""
    # Not installed_prefix: install() records it before the prefix exists or any file is
    # fetched, so a refused or failed first install would read as a lost drive.
    installed = profile.get(INSTALLED_PATHS_KEY)
    if isinstance(installed, Mapping):
        recorded = installed.get(kind)
        if isinstance(recorded, str) and recorded.strip() and _normalize(recorded) == target:
            return True
    if str(profile.get("last_played") or "").strip():
        return True
    if _has_playtime(profile_name):
        return True
    if data_dir is None and profile_name:
        try:
            data_dir = paths.profiles_dir() / profile_name
        except Exception:  # noqa: BLE001
            data_dir = None
    if _has_external_record(data_dir):
        return True

    # Ownership records (work inside Flatpak where /etc/fstab is hidden).
    # Add Game writes ``.nadare-game.json`` inside ``owned_dirs`` before first install:
    # if the wrapper folder is present and non-empty, the drive is mounted and the user
    # simply has not installed yet. If the wrapper itself vanished or is empty, the drive
    # or folder is gone.
    owned_dirs = profile.get("owned_dirs")
    if isinstance(owned_dirs, list):
        for entry in owned_dirs:
            if not isinstance(entry, str) or not entry.strip():
                continue
            wrapper = _normalize(entry)
            if target == wrapper or wrapper in target.parents:
                if not _is_missing_or_empty(wrapper):
                    return False
                # The wrapper's library folder still holds things: the drive is there and the
                # game was moved or deleted, which Find copies can repair (#1293).
                return wrapper.exists() or _is_missing_or_empty(wrapper.parent)

    owned_paths = profile.get("owned_paths")
    if isinstance(owned_paths, Mapping):
        keys = ("prefix", "wineprefix") if kind == "prefix" else (kind,)
        for key in keys:
            recorded = owned_paths.get(key)
            if not isinstance(recorded, str) or not recorded.strip():
                continue
            if _normalize(recorded) != target:
                continue
            # owned_paths is written when the game is added, before the folder exists, so it
            # proves nothing was installed (#2358). The drive is gone only when the library
            # folder holding the game folder is gone or empty too.
            parent = target.parent
            try:
                if (parent / _GAME_MANIFEST).is_file():
                    return False  # freshly added profile waiting for first install
            except OSError:
                pass
            if not _is_missing_or_empty(parent):
                return False  # the game folder is there: this part is just not made yet
            try:
                profiles_root = _normalize(paths.profiles_dir())
                if parent == profiles_root or profiles_root in parent.parents:
                    return False  # Nadare's own data folder: never an unplugged drive
            except Exception:  # noqa: BLE001
                pass
            return _is_missing_or_empty(parent.parent)
    return False


def _is_drive_root(path: Path) -> bool:
    """Whether ``path`` is a folder drives are mounted in, so drives come and go below it.

    udisks removes ``/run/media/<user>/<label>`` when a drive is unplugged, so a game path that
    is missing right under such a folder is a lost drive, not a deleted folder (#2360).
    """
    parts = path.parts
    if parts in {("/",), ("/", "mnt"), ("/", "var", "mnt"), ("/", "media"), ("/", "run", "media")}:
        return True
    if len(parts) == 3 and parts[:2] == ("/", "media"):
        return True
    return len(parts) == 4 and parts[:3] == ("/", "run", "media")


#: Mounted file systems that are not drives: an empty folder on them is not "on a drive that is
#: there". udisks can leave an empty ``/run/media/<user>/<label>`` behind on the ``/run`` tmpfs.
_SYSTEM_MOUNTS = frozenset({"/", "/run"})


def _real_mounts() -> frozenset[str] | None:
    """Mount points that show a whole file system, not a bind of one of its folders (#2364)."""
    mounted, _autofs, binds = _read_mountinfo_full()
    if mounted is None:
        return None
    return frozenset(mounted - binds)


def _nearest_mount(folder: Path, mounted: frozenset[str] | None) -> Path | None:
    if mounted is None:
        return None
    for candidate in (folder, *folder.parents):
        if str(candidate) in mounted:
            return candidate
    return None


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _drive_looks_gone(target: Path) -> bool:
    """Whether a missing or empty ``target`` looks like a drive that went away (#2360, #2362).

    Links are followed first, so a library or prefix linked to an unplugged drive is judged by
    where it points. Then the nearest folder that still exists decides:

    - a folder a drive is mounted on: the drive is there (#2364: ``/media/data``, ``/mnt``, a
      SteamOS SD card at ``/run/media/mmcblk0p1``);
    - a folder drives are mounted in (``/run/media/<user>``): the drive is gone;
    - a folder with other things in it: the drive is there, only this folder was deleted (as
      when a prefix is deleted to reset it; b33 then made a new one);
    - an empty folder right in a folder drives are mounted in (``/mnt/games``): a mount point
      with no drive on it;
    - an empty folder on a mounted drive, or in the home folder: deleted or emptied, the drive
      is there (b33 offered Install again);
    - any other empty folder: a mount point with no drive on it.

    Bind mounts of a folder (a Flatpak ``--filesystem=`` grant, Silverblue's ``/var``) are not
    drives: the empty folder they show can be a mount point whose drive is unplugged (#2364).

    Nadare's own data folder is never a lost drive.
    """
    real = Path(os.path.realpath(target))
    try:
        profiles_root = Path(os.path.realpath(paths.profiles_dir()))
        if _under(real, profiles_root):
            return False
    except Exception:  # noqa: BLE001
        pass
    for folder in (real, *real.parents):
        try:
            exists = folder.exists()
        except OSError:
            return True
        if not exists:
            continue
        real_mounts = _real_mounts()
        drives = None if real_mounts is None else real_mounts - _SYSTEM_MOUNTS
        if drives is not None and str(folder) in drives:
            return False
        if _is_drive_root(folder):
            return True
        if not _is_missing_or_empty(folder):
            return False
        if _is_drive_root(folder.parent) and not (drives and str(folder.parent) in drives):
            return True
        mount = _nearest_mount(folder, real_mounts)
        if mount is not None and str(mount) not in _SYSTEM_MOUNTS:
            return False
        try:
            home = Path(os.path.realpath(Path.home()))
        except (OSError, RuntimeError):
            return True
        return str(home) == "/" or not _under(folder, home)
    return True


def check_profile_storage(
    profile: Mapping[str, Any],
    *,
    install_dir: str | os.PathLike[str] | None = None,
    prefix: str | os.PathLike[str] | None = None,
    profile_name: str | None = None,
    data_dir: Path | None = None,
    for_removal: bool = False,
) -> StorageProblem | None:
    """Check a profile's game folder and Wine prefix for missing/unmounted storage."""
    checks: list[tuple[PathKind, str | os.PathLike[str]]] = []
    if install_dir is not None and os.fspath(install_dir):
        checks.append(("install_dir", install_dir))
    if prefix is not None and os.fspath(prefix):
        checks.append(("prefix", prefix))

    seen: set[Path] = set()
    for kind, raw in checks:
        target = _normalize(raw)
        if target in seen:
            continue
        seen.add(target)
        problem = check_path(target, kind=kind, for_removal=for_removal)
        if problem is not None:
            return problem
        if not _is_missing_or_empty(target):
            continue
        real = Path(os.path.realpath(target))
        if real != target:
            # Linked to another place: an unmounted drive there counts too (#2362).
            problem = check_path(real, kind=kind, for_removal=for_removal)
            if problem is not None:
                return dataclasses.replace(problem, path=target)
        if _removed_here(profile, target):
            continue
        if _has_prior_evidence(
            profile, target, kind, profile_name=profile_name, data_dir=data_dir
        ) and _drive_looks_gone(target):
            return StorageProblem(
                reason="missing_folder",
                path=target,
                kind=kind,
                message=_missing_message(target, kind),
            )
    return None


def missing_status(
    problem: StorageProblem, data: Mapping[str, Any] | None = None
) -> Status:
    """Build the standard ``Status(state='error')`` payload for a missing drive/folder."""
    payload: dict[str, Any] = dict(data) if data else {}
    payload.update(
        {
            "storage_missing": True,
            "missing_path": str(problem.path),
            "storage_reason": problem.reason,
            # A guess: the user may have removed the folder; the game page asks (#2368).
            "storage_unsure": problem.reason == "missing_folder",
            "can_install": False,
            "can_update": False,
            "can_repair": False,
            "can_quick_check": False,
        }
    )
    return Status(state="error", running=False, message=problem.message, data=payload)


def require_path(path: str | os.PathLike[str], *, kind: PathKind = "path") -> None:
    """Raise :class:`BackendError` when ``path`` is blocked or on an unmounted drive."""
    problem = check_path(path, kind=kind)
    if problem is not None:
        raise BackendError(problem.message)


def _backend_folder(backend: Any, method: str) -> Path | None:
    fn = getattr(backend, method, None)
    if not callable(fn):
        return None
    try:
        value = fn()
    except Exception:  # noqa: BLE001
        return None
    return Path(value) if isinstance(value, (str, os.PathLike)) and os.fspath(value) else None


def check_backend(backend: Any) -> StorageProblem | None:
    """Check storage for ``backend``, using its own ``_storage_problem`` when defined."""
    custom = getattr(backend, "_storage_problem", None)
    if callable(custom):
        return custom()
    ctx = getattr(backend, "ctx", None)
    profile = getattr(ctx, "profile", None)
    if not isinstance(profile, Mapping):
        profile = {}
    name = getattr(ctx, "name", None)
    data_dir = _backend_folder(ctx, "data_path") if ctx is not None else None
    install_dir = _backend_folder(backend, "install_dir")
    prefix = _backend_folder(backend, "prefix") or _backend_folder(backend, "_prefix")
    return check_profile_storage(
        profile,
        install_dir=install_dir,
        prefix=prefix,
        profile_name=name if isinstance(name, str) else None,
        data_dir=data_dir,
    )


def require_backend(backend: Any) -> None:
    """Raise :class:`BackendError` when ``backend``'s game folder or prefix is unavailable."""
    problem = check_backend(backend)
    if problem is not None:
        raise BackendError(problem.message)


def guard_launch(backend: Any) -> None:
    """Refuse Play when the game folder or prefix is on a missing/unmounted drive."""
    require_backend(backend)


def guard_install(backend: Any) -> None:
    """Refuse Install/Update when the target folder or prefix is on a missing/unmounted drive."""
    require_backend(backend)


__all__ = [
    "INSTALLED_PATHS_KEY",
    "REMOVED_HERE_KEY",
    "CACHE_TTL",
    "FSTAB",
    "MOUNTINFO",
    "PathKind",
    "Reason",
    "StorageProblem",
    "check_backend",
    "check_path",
    "check_profile_storage",
    "clear_cache",
    "guard_install",
    "guard_launch",
    "is_unmounted_mountpoint",
    "mark_removed_here",
    "missing_status",
    "require_backend",
    "require_path",
]
