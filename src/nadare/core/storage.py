# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Detect missing or unmounted game drives before Nadare writes or deletes (#2331).

One shared check used by backend ``status()``, pre-action guards (install, repair,
update, launch, prefix setup, external tools, patches), disk-space checks, and removal.
Never imports Qt or backends; safe to run off the GUI thread.
"""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import flatpakfs, folderproof, pairedstorage, paths
from .backends import BackendError, Status

Reason = Literal[
    "missing_folder",
    "flatpak_permission",
    "inaccessible",
    "linked_folder",
    "swapped_folder",
    "replaced_folder",
]
PathKind = Literal["install_dir", "prefix", "path"]

#: Kernel mount table (monkeypatched in tests).
MOUNTINFO = Path("/proc/self/mountinfo")
#: Short TTL for procfs mountinfo reads so rapid status probes stay cheap.
CACHE_TTL = 2.0

# Profile key a finished direct install writes: {"install_dir": ..., "prefix": ...} (#2331).
INSTALLED_PATHS_KEY = "installed_paths"
#: Profile key: folders the user said they removed when an empty folder could also be a drive
#: that is not connected (#2368). The check does not guess for these paths.
REMOVED_HERE_KEY = "storage_removed_here"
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


def clear_cache(*, wakes: bool = True) -> None:
    """Drop cached ``mountinfo`` parses (used by tests and after remounts).

    ``wakes`` also forgets which automounts recently failed to wake.
    """
    global _MOUNTINFO_CACHE
    with _CACHE_LOCK:
        _MOUNTINFO_CACHE = None
        if wakes:
            _WAKE_FAILED.clear()
            for key in [k for k, t in _WAKE_THREADS.items() if not t.is_alive()]:
                del _WAKE_THREADS[key]


def _unescape(field: str) -> str:
    """Decode octal escapes (``\\040`` etc.) used in ``mountinfo``."""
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


def mark_removed_here(profile: dict[str, Any], path: str | os.PathLike[str]) -> None:
    """Allow a fresh install here without exempting future installs (#2482, #2517)."""
    text = str(_normalize(path))
    missing_or_empty = _is_missing_or_empty(Path(text))
    installed = profile.get(INSTALLED_PATHS_KEY)
    if isinstance(installed, dict) and missing_or_empty:
        for key, value in list(installed.items()):
            if isinstance(value, str) and value.strip() and str(_normalize(value)) == text:
                del installed[key]
    # For a paired profile, also clear the removed half's pair proof so clicking Reinstall
    # does not loop back to missing_folder (#2517).
    if missing_or_empty and pairedstorage.is_paired(profile):
        raw_layout = profile.get(pairedstorage.LAYOUT_KEY)
        halves = raw_layout.get("halves") if isinstance(raw_layout, dict) else None
        if isinstance(halves, dict):
            for role in pairedstorage.ROLES:
                entry = halves.get(role)
                if not isinstance(entry, dict):
                    continue
                rec = entry.get("path")
                if isinstance(rec, str) and rec.strip() and str(_normalize(rec)) == text:
                    entry.pop("proof", None)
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


def check_path(
    path: str | os.PathLike[str], *, kind: PathKind = "path", for_removal: bool = False
) -> StorageProblem | None:
    """A bare path has no installation history. Only check sandbox access."""
    target = _normalize(path)
    # 1. Inside Flatpak, check sandbox permissions first so an ungranted path is never
    #    misreported as an unmounted drive.
    reason = flatpakfs.unreachable_reason(target)
    if reason is not None:
        return StorageProblem(
            reason="flatpak_permission", path=target, kind=kind, message=reason
        )
    return None


def _unavailable(target: Path) -> bool:
    """Bound the wait for an idle network share before inspecting a recorded folder."""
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
    return autofs_mp is not None or _is_missing_or_empty(target)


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


def _read_manifest_pair_info(wrapper: Path) -> tuple[str | None, str | None] | None:
    """Read ``(role, pair_id)`` from a schema-2 ``nadare-game.json`` without following links."""
    manifest = wrapper / "nadare-game.json"
    if manifest.is_symlink():
        return None
    try:
        fd = os.open(manifest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, 16 * 1024 + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > 16 * 1024:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("schema") != 2:
        return None
    role = data.get("role") if isinstance(data.get("role"), str) else None
    pair_id = data.get("pair_id") if isinstance(data.get("pair_id"), str) else None
    return role, pair_id


def _paths_overlap(a: Path, b: Path) -> bool:
    try:
        ra, rb = a.resolve(), b.resolve()
    except OSError:
        ra, rb = _normalize(a), _normalize(b)
    return ra == rb or ra in rb.parents or rb in ra.parents


def _inaccessible_dir(target: Path) -> bool:
    """True when ``target`` exists as a directory but cannot be read or entered."""
    try:
        info = os.lstat(target)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    return not os.access(target, os.R_OK | os.X_OK)


def _check_paired_storage(
    profile: Mapping[str, Any],
    layout: pairedstorage.PairedLayout,
    *,
    install_dir: str | os.PathLike[str] | None,
    prefix: str | os.PathLike[str] | None,
    for_removal: bool,
) -> StorageProblem | None:
    """Verify both recorded halves of a paired profile before any write or delete (#2517)."""
    rec_install = _normalize(layout.install.path)
    rec_prefix = _normalize(layout.prefix.path)
    rec_install_folder = _normalize(layout.install.folder) if layout.install.folder else None
    rec_prefix_folder = _normalize(layout.prefix.folder) if layout.prefix.folder else None

    inst_arg = _normalize(install_dir) if install_dir and os.fspath(install_dir) else None
    pref_arg = _normalize(prefix) if prefix and os.fspath(prefix) else None

    # When removal.tree_safety checks an extra path (e.g. a prefix backup) outside the two
    # halves, still run check_path on it, AND always validate both halves below (#2517).
    single_target: Path | None = None
    if for_removal and ((inst_arg is None) != (pref_arg is None)):
        single_target = inst_arg or pref_arg
        if (
            single_target is not None
            and not _paths_overlap(single_target, rec_install)
            and not _paths_overlap(single_target, rec_prefix)
        ):
            extra_problem = check_path(single_target, kind="path", for_removal=for_removal)
            if extra_problem is not None:
                return extra_problem

    check_install = rec_install if single_target is not None else (inst_arg or rec_install)
    check_prefix = rec_prefix if single_target is not None else (pref_arg or rec_prefix)
    if _paths_overlap(check_install, check_prefix):
        return StorageProblem(
            reason="swapped_folder",
            path=check_install,
            kind="install_dir",
            message=(
                f"Game folder and Wine prefix point to the same location ({check_install}). "
                "Check both paths before continuing."
            ),
        )

    specs: list[
        tuple[
            pairedstorage.Half,
            PathKind,
            Path,
            Path | None,
            dict[str, Any] | None,
        ]
    ] = [
        (
            layout.install,
            "install_dir",
            rec_install,
            rec_install_folder,
            layout.prefix.proof,
        ),
        (
            layout.prefix,
            "prefix",
            rec_prefix,
            rec_prefix_folder,
            layout.install.proof,
        ),
    ]

    installed = profile.get(INSTALLED_PATHS_KEY)
    raw_marks = profile.get(REMOVED_HERE_KEY)
    owned_paths = profile.get("owned_paths")
    removed_marks = {
        str(_normalize(m))
        for m in (raw_marks if isinstance(raw_marks, list) else ())
        if isinstance(m, str) and m.strip()
    }

    present_non_empty: dict[pairedstorage.Role, bool] = {}
    for half, kind, target, wrapper, other_proof in specs:
        role = half.role
        proof = half.proof
        problem = check_path(target, kind=kind, for_removal=for_removal)
        if problem is not None:
            return problem
        # #2517 Before the first sync there may be no proof. Compare the original
        # resolved path to catch a redirect above the wrapper, even for a fresh install.
        original = owned_paths.get(kind) if isinstance(owned_paths, Mapping) else None
        redirected = (
            not half.owned
            and isinstance(original, str)
            and profile[pairedstorage.LAYOUT_KEY]["halves"][role].get("owned") is True
            and _normalize(original) != paths.real(target)
        )
        if redirected or target.is_symlink() or (wrapper is not None and wrapper.is_symlink()):
            return StorageProblem(
                reason="linked_folder",
                path=target,
                kind=kind,
                message=(
                    f"Folder is a link ({target}). Nadare will not write to or delete "
                    "through a symlinked game folder or prefix."
                ),
            )
        if _inaccessible_dir(target):
            return StorageProblem(
                reason="inaccessible",
                path=target,
                kind=kind,
                message=f"Cannot access folder {target}: check drive permissions.",
            )
        other_role = (
            pairedstorage.ROLE_PREFIX
            if role == pairedstorage.ROLE_INSTALL
            else pairedstorage.ROLE_INSTALL
        )
        if wrapper is not None and wrapper.is_dir() and not wrapper.is_symlink():
            info = _read_manifest_pair_info(wrapper)
            if info is not None:
                m_role, m_pair_id = info
                if m_role == other_role:
                    return StorageProblem(
                        reason="swapped_folder",
                        path=target,
                        kind=kind,
                        message=(
                            f"Game folder and Wine prefix appear swapped ({target}). "
                            "Check both drives before continuing."
                        ),
                    )
                if m_pair_id is not None and m_pair_id != layout.pair_id:
                    return StorageProblem(
                        reason="replaced_folder",
                        path=target,
                        kind=kind,
                        message=(
                            f"Folder belongs to a different game ({target}). "
                            "Check its contents before continuing."
                        ),
                    )
        is_dir = False
        try:
            is_dir = target.is_dir()
        except OSError:
            is_dir = False
        unavailable = _unavailable(target)
        # Check proof only when the folder is actually present and non-empty: an empty mount
        # point after unplugging a drive is reported as missing_folder, not replaced_folder.
        # Pair proofs use matches_remountable so ntfs-3g/USB st_dev changes do not false-refuse.
        if not unavailable:
            # A file at either path is also a replacement. Never let an uninstall
            # delete the partner just because this half cannot hold a proof (#2517).
            if not is_dir or (proof is not None and not pairedstorage.verify_half_proof(half)):
                if other_proof is not None and folderproof.matches_remountable(
                    target, "pair", other_proof
                ):
                    return StorageProblem(
                        reason="swapped_folder",
                        path=target,
                        kind=kind,
                        message=(
                            f"Game folder and Wine prefix appear swapped ({target}). "
                            "Check both drives before continuing."
                        ),
                    )
                return StorageProblem(
                    reason="replaced_folder",
                    path=target,
                    kind=kind,
                    message=(
                        f"Folder was replaced outside Nadare ({target}). "
                        "Check its contents before continuing."
                    ),
                )
        present_non_empty[role] = not unavailable

    # Judge each half on its OWN install evidence (installed_paths[kind] or its own proof),
    # honor REMOVED_HERE_KEY, and always refuse when either half's drive looks gone (#2517).
    for half, kind, target, _wrapper, _other_proof in specs:
        role = half.role
        if present_non_empty.get(role, False):
            continue
        recorded_inst = installed.get(kind) if isinstance(installed, Mapping) else None
        half_installed = (
            isinstance(recorded_inst, str)
            and bool(recorded_inst.strip())
            and _normalize(recorded_inst) == target
        )
        half_removed_here = str(target) in removed_marks
        # A confirmed deletion clears its proof. A surviving or newer proof must
        # take priority over a stale Reinstall confirmation (#2517).
        if half.proof is not None or (half_installed and not half_removed_here):
            return StorageProblem(
                reason="missing_folder",
                path=target,
                kind=kind,
                message=f"Folder missing: connect the drive, or Reinstall ({target}).",
            )
        if _drive_looks_gone(target):
            return StorageProblem(
                reason="missing_folder",
                path=target,
                kind=kind,
                message=f"Drive not connected: connect the drive for {target}.",
            )
    return None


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
    layout = pairedstorage.active_layout(profile)
    if layout is not None:
        return _check_paired_storage(
            profile, layout, install_dir=install_dir, prefix=prefix, for_removal=for_removal
        )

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
        installed = profile.get(INSTALLED_PATHS_KEY)
        recorded = installed.get(kind) if isinstance(installed, Mapping) else None
        if not isinstance(recorded, str) or not recorded.strip() or _normalize(recorded) != target:
            continue
        if _unavailable(target):
            return StorageProblem(
                reason="missing_folder",
                path=target,
                kind=kind,
                message=f"Folder missing: connect the drive, or Reinstall ({target}).",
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


def installed_root(backend: Any) -> Path:
    require_backend(backend)
    root = Path(backend.install_dir())
    if not root.is_dir():
        raise BackendError("the game is not installed")
    return root.resolve()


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
    "installed_root",
    "INSTALLED_PATHS_KEY",
    "REMOVED_HERE_KEY",
    "CACHE_TTL",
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
    "mark_removed_here",
    "missing_status",
    "require_backend",
    "require_path",
]
