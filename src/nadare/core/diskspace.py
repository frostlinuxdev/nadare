# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Disk-space checks for downloads and installs.

Every download that knows its size up front can call :func:`check_space` before
opening a socket; the user gets one clear error instead of a half-written tree
when the target filesystem fills up. The check is advisory and racy by nature
(another process may claim the bytes first), but it catches the common case of
picking a tiny partition in the Add game wizard.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import fstype, pairedstorage, paths, process, storage
from .backends import BackendError

log = logging.getLogger(__name__)

#: Fraction of headroom added on top of ``needed_bytes``.
DEFAULT_MARGIN = 0.05
#: Minimum space checked/reserved for a Wine prefix on its own device (#2517).
PREFIX_SPACE_HINT = pairedstorage.PREFIX_MIN_FREE_BYTES


def _existing(path: str | os.PathLike[str]) -> Path:
    """The nearest existing ancestor of ``path`` (or the filesystem root)."""
    # os.path keeps an unknown "~name" as typed; Path.expanduser() raises for it.
    candidate = Path(os.path.expanduser(path))
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate


def free_bytes(path: str | os.PathLike[str]) -> int:
    """Free bytes available to the user on the filesystem holding ``path``.

    Raises :class:`BackendError` (not a raw ``OSError``) when the filesystem
    cannot be queried, e.g. the ancestor chosen by :func:`_existing` vanished
    between the ``exists`` check and ``statvfs``.
    """
    storage.require_path(path)
    candidate = _existing(path)
    try:
        stat = os.statvfs(candidate)
    except OSError as exc:
        raise BackendError(f"cannot read free space for {candidate}: {exc}") from exc
    return int(stat.f_bavail) * int(stat.f_frsize)


def mount_point(path: str | os.PathLike[str]) -> str:
    """The mount point of the filesystem holding ``path``."""
    candidate = _existing(path)
    while not os.path.ismount(candidate):
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return str(candidate)


_UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def human_size_parts(size: float) -> tuple[float, int, str]:
    """The number, decimal places and unit behind :func:`human_size`.

    Keeping the unit choice here lets the GUI format the number with the user's
    locale without a second size formatter.
    """
    value = float(max(0, size))
    if value < 1024:
        return float(int(value)), 0, "B"
    unit = 0
    decimals = 0
    while unit < len(_UNITS) - 1:
        value /= 1024
        unit += 1
        decimals = 1 if value < 10 else 0
        if value < 1024 and round(value, decimals) < 1024:
            break
    rounded = round(value, decimals)
    if rounded == int(rounded):
        return float(int(rounded)), 0, _UNITS[unit]
    return rounded, decimals, _UNITS[unit]


def human_size(size: float) -> str:
    """The one byte-size format of the app: ``512 B``, ``1.5 KiB``, ``13 MiB``, ``1.5 GiB``.

    Binary units, labelled as such; three significant digits; a size that rounds up to 1024
    moves to the next unit (``1 MiB``, never ``1024 KiB``).
    """
    value, decimals, unit = human_size_parts(size)
    if unit == "B":
        return f"{int(value)} B"
    return f"{value:.{decimals}f} {unit}"


def human_speed(bytes_per_second: float) -> str:
    """A transfer speed in the same format; ``-- MiB/s`` while nothing is known yet."""
    if bytes_per_second <= 0:
        return "-- MiB/s"
    return f"{human_size(bytes_per_second)}/s"


def free_needed(needed_bytes: int, margin: float = DEFAULT_MARGIN) -> int:
    """The free space :func:`check_space` asks for ``needed_bytes``: the need plus the margin.

    Every "keep about X free" text uses this figure, so the page, the install sheet and the
    "Not enough disk space" error name one number (they had shown 85 and 89 GiB).
    """
    if needed_bytes <= 0:
        return 0
    return int(needed_bytes * (1.0 + max(0.0, margin)))


def check_space(
    path: str | os.PathLike[str],
    needed_bytes: int,
    margin: float = DEFAULT_MARGIN,
) -> None:
    """Raise :class:`BackendError` (code 4) when ``path`` has too little room.

    ``needed_bytes`` is the size still to be written; ``margin`` is extra
    headroom (5% by default) so a nearly-full disk is rejected before a download
    starts. A non-positive need never raises — the caller had nothing to write.
    """
    if needed_bytes <= 0:
        return
    required = free_needed(needed_bytes, margin)
    available = free_bytes(path)
    if available < required:
        mount = mount_point(path)
        raise BackendError(
            f"Not enough disk space on {mount}: "
            f"need {human_size(required)}, {human_size(available)} free",
            code=4,
        )


def check_files(path: str | os.PathLike[str], new_files: int) -> None:
    """Raise :class:`BackendError` (code 4) when ``path`` cannot hold ``new_files`` more files.

    Each new file takes a file entry (inode). Direct installs are often hundreds of thousands
    of small files, and a filesystem with few inodes (an image file, a small volume, some
    NAS shares) passed the byte check and failed near the end, on every retry (#2015, audit
    11-30 P01 F6). A filesystem that reports no inode total (btrfs, many FUSE ones) has no
    such limit, and one that cannot be queried is left to the byte check.
    """
    if new_files <= 0:
        return
    storage.require_path(path)
    candidate = _existing(path)
    try:
        stat = os.statvfs(candidate)
    except OSError:
        return
    if not stat.f_files:
        return
    available = int(stat.f_favail)
    if available < new_files:
        raise BackendError(
            f"Not enough free file entries (inodes) on {mount_point(path)}: the install "
            f"writes {new_files:,} new files and only {available:,} more can be created",
            code=4,
        )


def check_file_sizes(
    path: str | os.PathLike[str], files: Iterable[tuple[str, int | None]]
) -> None:
    """Raise :class:`BackendError` (code 4) when a file is too big for the drive at ``path``.

    ``files`` are ``(name, bytes)``. A FAT32 drive holds no file of 4 GiB: the download went
    that far, was retried from there, and ended with "File too large".
    """
    limit = fstype.max_file_size(path)
    if limit is None:
        return
    name, size = max(files, key=lambda item: item[1] or 0, default=("", 0))
    if (size or 0) > limit:
        raise BackendError(
            f"The drive at {mount_point(path)} is formatted as FAT32, which cannot hold files "
            f"of 4 GiB or more. {name.rsplit('/', 1)[-1]} has {human_size(size)}. "
            "Pick a folder on another drive.",
            code=4,
        )


def tree_bytes(path: str | os.PathLike[str], *, limit: int = 500_000) -> int:
    """Bytes of the regular files under ``path`` (0 when missing); symlinks are not followed.

    Looks at no more than ``limit`` entries: a huge tree only needs to be "large".
    """
    total = 0
    seen = 0
    stack = [str(path)]
    while stack and seen < limit:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    seen += 1
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def live_install_size(backend: object) -> int:
    """Install bytes the backend last resolved and cached, or 0 when it has none (#1967).

    A backend whose download source knows its own size answers from the plan its background
    update check resolved. Read-only and cheap; a failure is 0, never an exception, because a
    size estimate must not block an install.
    """
    reader = getattr(backend, "published_install_sizes", None)
    if not callable(reader):
        return 0
    try:
        found = reader()
        return max(0, int(found[1])) if found else 0
    except Exception:  # noqa: BLE001 - a size estimate must never block an install
        return 0


def check_paired_space(
    install_dir: str | os.PathLike[str],
    install_bytes: int,
    prefix_dir: str | os.PathLike[str],
    prefix_bytes: int = PREFIX_SPACE_HINT,
    *,
    margin: float = DEFAULT_MARGIN,
) -> None:
    """Check free space for a paired game: combined on one device, separate on two (#2517)."""
    need_install = max(0, int(install_bytes))
    need_prefix = max(0, int(prefix_bytes))
    if _device(install_dir) == _device(prefix_dir):
        check_space(install_dir, need_install + need_prefix, margin=margin)
        return
    check_space(install_dir, need_install, margin=margin)
    check_space(prefix_dir, need_prefix, margin=margin)


def written_bytes(backend: object, path: Path) -> int:
    """What ``path`` already holds of the install ``backend`` is about.

    A game with two editions side by side names the one this install does not fill (#2829).
    """
    other = getattr(backend, "other_edition_folder", None)
    unused = tree_bytes(other()) if callable(other) else 0
    return max(0, tree_bytes(path) - unused)


def install_space(
    backend: object, margin: float = DEFAULT_MARGIN
) -> tuple[int, Path] | None:
    """Refuse a fresh install that cannot fit where ``backend`` writes it.

    The size is the chosen install variant (e.g. WuWa's quality) when the backend offers
    one; what is already on disk (a resumed install) counts as written. Returns
    ``(size, folder)`` for the caller's wording, or ``None`` when either is unknown.
    """
    from . import execmount

    storage.guard_install(backend)
    execmount.guard_install(backend)  # games cannot run from a noexec drive (#1861)
    folder = getattr(backend, "install_dir", None)
    size = install_estimate(backend)
    if not size or not callable(folder):
        return None
    path = Path(folder())
    needed = max(0, size - written_bytes(backend, path))
    profile = getattr(getattr(backend, "ctx", None), "profile", None)
    prefix_fn = getattr(backend, "prefix", None)
    if isinstance(profile, dict) and pairedstorage.is_paired(profile) and callable(prefix_fn):
        prefix_path = Path(prefix_fn())
        prefix_needed = (
            0
            if (prefix_path / "drive_c").is_dir()
            else max(0, PREFIX_SPACE_HINT - tree_bytes(prefix_path))
        )
        check_paired_space(path, needed, prefix_path, prefix_needed, margin=margin)
    else:
        check_space(path, needed, margin=margin)
    return size, path


def install_estimate(backend: object) -> int:
    """Use the same quality and peak size for the space check and reservation (#2479)."""
    from . import backends as core_backends

    kind = str(getattr(backend, "kind", "") or "")
    # The peak: a fresh install may keep its archive while the tree unpacks (#1809).
    peak = getattr(backend, "install_space_hint", None)
    size = peak or getattr(backend, "install_size_hint", None)
    # What the background check last saw the resolved plan weigh beats the offline constant
    # (#1967); the plan already reflects the profile's install choice. A declared peak (an
    # archive kept alongside the tree) still wins when it is larger.
    live = live_install_size(backend)
    if live > 0:
        size = max(live, int(peak or 0))
    elif size:
        asked = core_backends.install_choice(kind) if kind else None
        if asked is not None:
            option, sizes = asked
            profile = getattr(getattr(backend, "ctx", None), "profile", None)
            if isinstance(profile, dict):
                # Top level, else ``extra`` (the backends' rule; core must not import backends).
                chosen = profile.get(option.key)
                extra = profile.get("extra")
                if chosen in (None, "") and isinstance(extra, dict):
                    chosen = extra.get(option.key)
                if chosen in (None, ""):
                    chosen = option.default
                # Trimmed and case-blind, as the backends read it ("UHD" is uhd; stress s3 F4).
                choice_size = sizes.get(str(chosen).strip().lower()) or sizes.get(
                    str(option.default).strip().lower()
                )
                if choice_size:
                    size = choice_size
    return int(size or 0)


def _device(path: str | os.PathLike[str]) -> int:
    """The id of the filesystem holding ``path`` (0 when it cannot be read)."""
    try:
        return os.stat(_existing(path)).st_dev
    except OSError:
        return 0


def _reservation_file(path: str | os.PathLike[str]) -> Path:
    """The shared record for reservations on the filesystem holding ``path``.

    Keyed by filesystem, not folder: two installs into one folder are already refused by
    the install lock; the case to catch is two processes filling one disk with two games.
    """
    digest = hashlib.sha256(str(_device(path)).encode("utf-8")).hexdigest()[:32]
    return paths.state_dir() / "reservations" / f"{digest}.json"


#: This process's identity in the shared reservation records (#1473). A pid is not one: every
#: ``flatpak run`` has its own PID namespace, so two Nadare processes can share a pid, and a
#: pid from another namespace looks dead. The instance's liveness is a flock on its own file,
#: which every process on the same filesystem sees, and which the kernel drops when it dies.
_INSTANCE = uuid.uuid4().hex
_INSTANCE_RE = re.compile(r"[0-9a-f]{32}")
_LEASE: tuple[Path, int] | None = None  # (lease file, the descriptor holding its flock)
#: Guards ``_LEASE`` itself, so the lease does not rely on its caller holding ``_LOCK``
#: (#2322 architecture 9).
_LEASE_LOCK = threading.Lock()


def _lease_path(instance: str) -> Path:
    return paths.state_dir() / "reservations" / "live" / f"{instance}.lock"


def _hold_instance_lease() -> bool:
    """Hold this process's lease (once, for its whole life); False when it cannot."""
    with _LEASE_LOCK:
        return _hold_instance_lease_locked()


def _hold_instance_lease_locked() -> bool:
    global _LEASE
    path = _lease_path(_INSTANCE)
    if _LEASE is not None and _LEASE[0] == path:
        return True
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        log.debug("could not create the reservation lease %s: %s", path, exc)
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        log.debug("could not hold the reservation lease %s: %s", path, exc)
        return False
    if _LEASE is not None:  # the state folder moved (a test's HOME): the old lease is moot
        os.close(_LEASE[1])
    _LEASE = (path, fd)
    return True


def _instance_alive(instance: str) -> bool | None:
    """Whether ``instance``'s lease is held; ``None`` when that cannot be told."""
    path = _lease_path(instance)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        try:
            path.unlink()  # a dead instance's file: tidy it up
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def _record_alive(record: dict[str, object]) -> bool:
    instance = record.get("instance")
    if isinstance(instance, str):
        alive = _instance_alive(instance)
        if alive is not None:
            return alive
    return _pid_alive(int(record["pid"]))  # a b24 record, or a filesystem without flock


def _is_mine(record: dict[str, object]) -> bool:
    """This process's own record (its in-memory promise already counts it)."""
    instance = record.get("instance")
    if isinstance(instance, str):
        return instance == _INSTANCE
    return int(record["pid"]) == os.getpid()


def _pid_alive(pid: int) -> bool:
    return process.pid_alive(pid)


def _read_records(handle) -> list[dict[str, object]]:
    """Valid records still owned by a live process (dead pids are ignored)."""
    handle.seek(0)
    try:
        payload = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(payload, list):
        return []
    records: list[dict[str, object]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            record = {
                "pid": int(item["pid"]),
                "owner": str(item["owner"]),
                "device": int(item["device"]),
                "amount": int(item["amount"]),
                "free_at_start": int(item["free_at_start"]),
                "path": str(item["path"]),
                "token": str(item["token"]),
            }
        except (KeyError, TypeError, ValueError):
            continue
        instance = item.get("instance")
        if isinstance(instance, str) and _INSTANCE_RE.fullmatch(instance):
            record["instance"] = instance
        if _record_alive(record):
            records.append(record)
    return records


def _write_records(handle, records: list[dict[str, object]]) -> None:
    handle.seek(0)
    handle.truncate()
    json.dump(records, handle)
    handle.flush()
    os.fsync(handle.fileno())


def _open_records(path: Path):
    handle = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except OSError as exc:
        log.debug("could not open disk reservation record %s: %s", path, exc)
        if handle is not None:
            handle.close()
        return None
    return handle


def _close_records(handle) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    handle.close()


def _file_outstanding(records: list[dict[str, object]], device: int, exclude: str) -> int:
    """Bytes promised by other processes on this install folder."""
    total = 0
    for record in records:
        if _is_mine(record):  # this process's _PROMISES already counts it
            continue
        if int(record["device"]) != device or str(record["owner"]) == exclude:
            continue
        try:
            written = max(0, int(record["free_at_start"]) - free_bytes(str(record["path"])))
        except BackendError:
            written = 0
        total += max(0, int(record["amount"]) - written)
    return total


@dataclass
class _Promise:
    amount: int  # bytes the install still had to write when it reserved
    free_at_start: int
    path: Path
    token: str


#: What running installs have promised, per filesystem and owner (#770).
_PROMISES: dict[tuple[int, str], _Promise] = {}
_LOCK = threading.Lock()


def _outstanding(device: int, exclude: str) -> int:
    """Bytes other installs on ``device`` have promised and not written yet.

    A promise shrinks as free space drops: the bytes that left the disk since the install
    reserved are taken as its own. With two installs writing at once that counts the same
    bytes twice, so the estimate errs towards allowing, never towards refusing.
    """
    total = 0
    for (dev, owner), promise in list(_PROMISES.items()):
        if dev != device or owner == exclude:
            continue
        try:
            written = max(0, promise.free_at_start - free_bytes(promise.path))
        except BackendError:
            written = 0
        total += max(0, promise.amount - written)
    return total


class Reservation:
    """Space an install has promised for as long as it runs; use it as a context manager."""

    def __init__(
        self, owner: str, device: int, promise: _Promise, record: Path
    ) -> None:
        self.owner = owner
        self._device = device
        self._promise = promise
        self._record = record
        self._released = False

    def _release_record(self) -> None:
        handle = _open_records(self._record)
        if handle is None:
            return
        try:
            records = _read_records(handle)
            kept = [r for r in records if str(r["token"]) != self._promise.token]
            if len(kept) != len(records):
                try:
                    _write_records(handle, kept)
                except OSError as exc:
                    log.debug("could not update disk reservation record: %s", exc)
        finally:
            _close_records(handle)

    def release(self) -> None:
        with _LOCK:
            if self._released:
                return
            self._released = True
            key = (self._device, self.owner)
            # Only our own promise: a newer one for the same owner must survive.
            if _PROMISES.get(key) is self._promise:
                del _PROMISES[key]
            self._release_record()

    def __enter__(self) -> Reservation:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def reserve(
    path: str | os.PathLike[str],
    needed_bytes: int,
    *,
    owner: str,
    margin: float = DEFAULT_MARGIN,
) -> Reservation:
    """Promise ``needed_bytes`` of ``path``'s filesystem to ``owner`` for one install.

    A lone install is never refused here (the per-file checks keep deciding that, and a size
    estimate must not block an install that would have fitted). It is refused only when other
    running installs have promised so much of the same filesystem that the two cannot both fit.
    """
    needed = max(0, int(needed_bytes))
    device = _device(path)
    record_file = _reservation_file(path)
    with _LOCK:
        handle = _open_records(record_file)
        try:
            records = _read_records(handle) if handle is not None else []
            others = _outstanding(device, exclude=owner) + _file_outstanding(
                records, device, owner
            )
            available = free_bytes(path)
            if others > 0 and needed > 0:
                required = int(needed * (1.0 + max(0.0, margin)))
                if available - others < required:
                    raise BackendError(
                        f"Not enough disk space on {mount_point(path)} for both installs: this "
                        f"one needs about {human_size(needed)}, {human_size(available)} is free "
                        f"and {human_size(others)} is still promised to other installs. Wait for "
                        "the other install to finish, or choose another folder.",
                        code=4,
                    )
            promise = _Promise(needed, available, Path(path), uuid.uuid4().hex)
            _PROMISES[(device, owner)] = promise
            if handle is not None:
                records = [r for r in records if str(r["owner"]) != owner]
                mine = {"instance": _INSTANCE} if _hold_instance_lease() else {}
                records.append(
                    {
                        **mine,
                        "pid": os.getpid(),
                        "owner": owner,
                        "device": device,
                        "amount": needed,
                        "free_at_start": available,
                        "path": str(promise.path),
                        "token": promise.token,
                    }
                )
                try:
                    _write_records(handle, records)
                except OSError as exc:
                    log.debug("could not write disk reservation record: %s", exc)
        finally:
            _close_records(handle)
    return Reservation(owner, device, promise, record_file)


class MultiReservation:
    """Multiple per-device reservations released together for paired storage (#2517)."""

    def __init__(self, reservations: list[Reservation]) -> None:
        self._reservations = list(reservations)

    def release(self) -> None:
        for res in reversed(self._reservations):
            res.release()

    def __enter__(self) -> MultiReservation:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def reserve_paired(
    install_dir: str | os.PathLike[str],
    install_bytes: int,
    prefix_dir: str | os.PathLike[str],
    prefix_bytes: int = PREFIX_SPACE_HINT,
    *,
    owner: str,
    margin: float = DEFAULT_MARGIN,
) -> Reservation | MultiReservation:
    """Reserve space for a paired install across one or two devices (#2517)."""
    need_install = max(0, int(install_bytes))
    need_prefix = max(0, int(prefix_bytes))
    if _device(install_dir) == _device(prefix_dir):
        return reserve(install_dir, need_install + need_prefix, owner=owner, margin=margin)
    first = reserve(install_dir, need_install, owner=owner, margin=margin)
    try:
        second = reserve(prefix_dir, need_prefix, owner=owner, margin=margin)
    except BaseException:
        first.release()
        raise
    return MultiReservation([first, second])


__all__ = [
    "DEFAULT_MARGIN",
    "PREFIX_SPACE_HINT",
    "free_needed",
    "MultiReservation",
    "Reservation",
    "check_paired_space",
    "check_space",
    "install_estimate",
    "live_install_size",
    "reserve",
    "reserve_paired",
    "tree_bytes",
    "free_bytes",
    "human_size",
    "human_size_parts",
    "human_speed",
    "mount_point",
]
