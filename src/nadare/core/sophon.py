# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""HoYo's "Sophon" chunked downloads.

A Sophon build is a small zstd-compressed protobuf manifest that lists every
file of the game together with the chunks it is made of. Each chunk is its own
zstd frame on the CDN and is addressed by name, so an install can fetch only
the chunks that are missing or damaged and resume at chunk granularity.

Only the standard library plus :mod:`zstandard` (imported lazily) is used here; this module
deliberately does not import :mod:`nadare.core.directdl`.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import logging
import os
import re
import shutil
import stat
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import CancelledError as FutureCancelled
from concurrent.futures import as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import atomicfile, diskspace, paths
from . import download as download_module
from .download import DownloadError
from .events import Cancel, Cancelled, CombinedCancel, Emitter, Event, emitter
from .runlog import ContextThreadPoolExecutor as ThreadPoolExecutor
from .scratch import clear_scratch

log = logging.getLogger(__name__)

#: Manifest file entries with this ``type`` are directories, not files.
_DIRECTORY_TYPE = 64
#: Never run more chunk workers than this, however large ``workers`` is.
_MAX_WORKERS = 32
#: Marker directory (same as :mod:`directdl`).
STATE_DIR = ".nadare"
LDIFF_DIR = "ldiff"
#: A chunk name is used as a file name in the predownload cache. Only this shape is accepted:
#: no path separators, no leading dot, and short enough for every filesystem.
_CHUNK_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,199}")


class SophonError(RuntimeError):
    """A manifest, a chunk or the local install is invalid.

    Its text reaches the run log and the error dialog, so every URL in it is cut to
    scheme, host and path (no query string, fragment or userinfo).
    """

    def __init__(self, *args: object) -> None:
        args = tuple(
            download_module.public_text(a) if isinstance(a, str) else a for a in args
        )
        super().__init__(*args)


class _ProtobufDecodeError(SophonError):
    """A protobuf wire or UTF-8 decode failure (retried when loading a manifest)."""


class _ManifestDamaged(SophonError):
    """A manifest failed integrity or decode checks in transit."""


def _zstd() -> Any:
    """The ``zstandard`` module, imported on first use so only Sophon installs need it."""
    try:
        import zstandard
    except ImportError as exc:
        raise SophonError(
            "the 'zstandard' Python package is missing; install it (pip install zstandard)"
        ) from exc
    return zstandard


@dataclass(frozen=True)
class ChunkEntry:
    name: str
    md5: str
    offset: int
    size: int
    csize: int
    cmd5: str


@dataclass(frozen=True)
class FileEntry:
    path: str
    size: int
    md5: str
    chunks: tuple[ChunkEntry, ...]


@dataclass(frozen=True)
class PatchSource:
    """Where the publisher's per-file diffs from one installed version are (#1937)."""

    #: The installed version the diffs start from (a ``diff_tags`` entry).
    tag: str
    #: The patch manifest (zstd-compressed protobuf).
    manifest_url: str
    #: MD5 hex digest of the unpacked patch manifest, when the publisher gives one.
    manifest_md5: str = ""
    #: Diff blobs are ``<diff_url>/<blob id><diff_suffix>``.
    diff_url: str = ""
    diff_suffix: str = ""
    #: What the diffs from :attr:`tag` weigh, when the publisher says (``stats[tag]``); else 0.
    download_bytes: int = 0


#: HoYo names a voice package ``<game>-<version>-audio-<language>``, ZZZ 3.4 split into
#: numbered chapter parts (``...-audio-en-us-10101``).
_VOICE_RE = re.compile(r"(?:^|-)audio-([a-z]{2}-[a-z]{2})(?:-\d+)?$")
_VOICE_NAMES = {"en-us": "English", "ja-jp": "Japanese", "zh-cn": "Chinese", "ko-kr": "Korean"}


def describe(pkg: SophonPackage) -> str:
    """What a package is, for the player: "the game files" or "English voices" (#2196)."""
    match = _VOICE_RE.search(pkg.name)
    if match is None:
        return "the game files"
    code = match.group(1)
    name = _VOICE_NAMES.get(code)
    return f"{name} voices" if name else f"voices ({code})"


def _checking_reporter(say: Emitter, total: int, *, every: int = 0) -> Callable[[], None]:
    """A tick per checked file; says "n of total" every ``every`` files and at the end.

    The scan of the installed files can hash tens of GB; archives already said so (#2196).
    """
    every = every or max(1000, total // 20)
    done = 0
    lock = threading.Lock()

    def tick() -> None:
        nonlocal done
        with lock:
            done += 1
            current = done
        if current % every == 0 or current == total:
            say(Event("step", f"Checking the files already on disk: {current:,} of {total:,}"))

    return tick


@dataclass(frozen=True)
class SophonPackage:
    name: str
    manifest_url: str
    chunk_url: str
    manifest_id: str
    size: int
    #: A pattern (``re.fullmatch``) for the names of earlier versions of this package. HoYo names
    #: packages after the version, so an update's ledger never met the old one: nothing was pruned
    #: and the old ledger kept its files forever (ZZZ 3.2.0 -> 3.3.0: 3.57 GiB).
    supersedes: str = ""
    #: What the package downloads, when the publisher says (``stats.compressed_size``; 0 when
    #: it does not). :attr:`size` is what it leaves on disk (#1966).
    compressed_size: int = 0
    #: MD5 hex digest of the unpacked manifest, when the publisher provides one.
    manifest_md5: str = ""
    #: Byte length of the compressed manifest, when the publisher provides one.
    manifest_size: int | None = None
    #: Appended to every chunk URL (the publisher's ``chunk_download.url_suffix``; empty today).
    chunk_suffix: str = ""
    #: Game paths the player deleted inside the game itself (#1959). A manifest entry whose
    #: path contains one of them (case-insensitively) is not fetched again; one already on
    #: disk is not removed either.
    exclude: frozenset[str] = frozenset()
    #: Given the name of an earlier version of this package (an installed ledger matching
    #: :attr:`supersedes`), that version's package, or ``None``. Its manifest says where the
    #: old chunks are on disk, so a chunk that moved to another file or offset is copied rather
    #: than downloaded (#1964). Called once per sync, and only when such a ledger exists.
    previous: Callable[[str], SophonPackage | None] | None = field(
        default=None, compare=False, repr=False
    )
    patch: Callable[[str], PatchSource | None] | None = field(
        default=None, compare=False, repr=False
    )


# ---------------------------------------------------------------------------
# A tiny protobuf reader
# ---------------------------------------------------------------------------
def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise _ProtobufDecodeError("truncated protobuf varint")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift > 63:
            raise _ProtobufDecodeError("protobuf varint is too long")


def _read_fields(data: bytes) -> list[tuple[int, int, Any]]:
    """Decode one message into ``(field_number, wire_type, value)`` triples."""
    fields: list[tuple[int, int, Any]] = []
    pos = 0
    while pos < len(data):
        key, pos = _read_varint(data, pos)
        number, wire = key >> 3, key & 0x07
        if number == 0:
            raise _ProtobufDecodeError("protobuf field number 0")
        if wire == 0:
            value, pos = _read_varint(data, pos)
        elif wire == 1:
            if pos + 8 > len(data):
                raise _ProtobufDecodeError("truncated protobuf fixed64")
            value = data[pos : pos + 8]
            pos += 8
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            if pos + length > len(data):
                raise _ProtobufDecodeError("truncated protobuf field")
            value = data[pos : pos + length]
            pos += length
        elif wire == 5:
            if pos + 4 > len(data):
                raise _ProtobufDecodeError("truncated protobuf fixed32")
            value = data[pos : pos + 4]
            pos += 4
        else:
            raise _ProtobufDecodeError(f"unsupported protobuf wire type {wire}")
        fields.append((number, wire, value))
    return fields


def _string(value: bytes, label: str) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _ProtobufDecodeError(f"invalid UTF-8 in {label}") from exc


def _safe_relative_path(path: str) -> str:
    """Return ``path`` or raise :class:`SophonError` for an unsafe one."""
    try:
        return paths.check_relative(path, paths.SOPHON_PATHS)
    except paths.PathProblem as exc:
        if exc.code == "not-string" or exc.code == "empty":
            message = "path must not be empty"
        elif exc.code == "backslash":
            message = f"path must not contain a backslash: {path!r}"
        elif exc.code == "nul":
            message = f"path must not contain a NUL: {path!r}"  # #1207 b104
        elif exc.code == "absolute":
            message = f"path must be relative: {path!r}"
        elif exc.code == "component":
            message = f"unsafe path component in {path!r}"
        elif exc.code == "nadare-owned":
            message = f"path is inside a Nadare-owned folder: {path!r}"
        else:
            message = f"unsafe path: {path!r}"
        raise SophonError(message) from None


def _target_path(root: Path, relative: str) -> Path:
    """Resolve a manifest path while rejecting symlinks below the install root.

    The root itself may be a symlink; only components beneath it are forbidden.
    """
    relative = _safe_relative_path(relative)
    root_real = Path(os.path.realpath(root))
    target = root / relative
    parts = relative.split("/")
    current = root
    for index, part in enumerate(parts):
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SophonError(f"cannot inspect install path {relative!r}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise SophonError(f"symlink in install path {relative!r}")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(mode):
                raise SophonError(f"unsafe path {relative!r}: {part!r} is not a folder")
        elif not stat.S_ISREG(mode):
            # A manifest file may not replace a folder that is already installed.
            raise SophonError(f"unsafe path {relative!r}: a folder is in the way")

    try:
        parent_real = Path(os.path.realpath(target.parent))
        if os.path.commonpath((str(root_real), str(parent_real))) != str(root_real):
            raise SophonError(f"install path escapes root: {relative!r}")
    except ValueError as exc:
        raise SophonError(f"install path escapes root: {relative!r}") from exc
    return target


def _parse_chunk(data: bytes) -> ChunkEntry:
    name = ""
    md5 = ""
    cmd5 = ""
    offset = size = csize = 0
    for number, wire, value in _read_fields(data):
        if number == 1 and wire == 2:
            name = _string(value, "chunk name")
        elif number == 2 and wire == 2:
            md5 = _string(value, "chunk md5")
        elif number == 3 and wire == 0:
            offset = value
        elif number == 4 and wire == 0:
            csize = value
        elif number == 5 and wire == 0:
            size = value
        elif number == 7 and wire == 2:
            cmd5 = _string(value, "chunk compressed md5")
    if not name:
        raise SophonError("chunk has no name")
    if size > _MAX_CHUNK_BYTES or csize > _MAX_CHUNK_BYTES:
        raise SophonError(
            f"chunk {name!r} declares an implausible size ({size}/{csize} bytes)"
        )
    if offset < 0 or size < 0 or csize < 0:
        raise SophonError(f"chunk {name!r} declares a negative size")
    return ChunkEntry(name=name, md5=md5, offset=offset, size=size, csize=csize, cmd5=cmd5)


def _parse_file(data: bytes) -> FileEntry | None:
    path = ""
    md5 = ""
    size = 0
    file_type = 0
    chunks: list[ChunkEntry] = []
    for number, wire, value in _read_fields(data):
        if number == 1 and wire == 2:
            path = _string(value, "file name")
        elif number == 2 and wire == 2:
            chunks.append(_parse_chunk(value))
        elif number == 3 and wire == 0:
            file_type = value
        elif number == 4 and wire == 0:
            size = value
        elif number == 5 and wire == 2:
            md5 = _string(value, "file md5")
    if file_type == _DIRECTORY_TYPE:
        return None
    if not path:
        raise SophonError("file has no name")
    if size < 0 or size > _MAX_FILE_BYTES:
        raise SophonError(f"file {path!r} declares an implausible size ({size} bytes)")
    for chunk in chunks:
        if chunk.offset + chunk.size > size:
            raise SophonError(f"file {path!r} has a chunk outside its declared size")
    # The chunks must tile the file: an uncovered stretch would be written as zeros and the file
    # called complete (#865).
    cursor = 0
    for chunk in sorted(chunks, key=lambda c: c.offset):
        if chunk.offset != cursor:
            raise SophonError(f"the chunks of {path!r} do not cover the file without gaps")
        cursor += chunk.size
    if cursor != size:
        raise SophonError(
            f"the chunks of {path!r} do not cover the file ({cursor} of {size} bytes)"
        )
    path = _safe_relative_path(path)
    return FileEntry(path=path, size=size, md5=md5, chunks=tuple(chunks))


#: The suffix a sync stages a changed file under; no manifest member may end in it.
_STAGING_SUFFIX = ".nadare-new"


def parse_manifest(data: bytes) -> list[FileEntry]:
    """Parse a decompressed ``Manifest`` protobuf into its files (directories dropped)."""
    entries: list[FileEntry] = []
    seen: set[str] = set()
    for number, wire, value in _read_fields(data):
        if number == 1 and wire == 2:
            entry = _parse_file(value)
            if entry is not None:
                if entry.path in seen:
                    raise SophonError(f"the manifest lists {entry.path!r} twice")
                # A sync stages files under this suffix and deletes leftovers of that name, which
                # would delete such a member (audit 11-30 P04 F8, #2015).
                if entry.path.lower().endswith(_STAGING_SUFFIX):
                    raise SophonError(f"the manifest lists {entry.path!r}, a reserved name")
                seen.add(entry.path)
                entries.append(entry)
    return entries


# ---------------------------------------------------------------------------
# syncing
# ---------------------------------------------------------------------------
def _marker_path(pkg: SophonPackage, root: Path) -> Path:
    return root / STATE_DIR / f"sophon-{pkg.name}.done"


def is_done(pkg: SophonPackage, root: Path) -> bool:
    marker = _marker_path(pkg, root)
    try:
        return atomicfile.read_regular_text(marker) == pkg.manifest_id
    except (OSError, UnicodeError):
        return False


def _ledger_path(pkg: SophonPackage, root: Path) -> Path:
    return root / STATE_DIR / f"sophon-{pkg.name}.files"


def _validate_ledger_entry(entry: str, ledger: Path) -> str:
    """Return a ledger path, or raise :class:`SophonError` when it is unsafe."""
    try:
        # The same shared validator direct downloads use: it also refuses NUL and .nadare.
        return paths.check_relative(entry, paths.SOPHON_PATHS)
    except paths.PathProblem as exc:
        raise SophonError(f"unsafe path in {ledger.name}: {entry!r} ({exc.code})") from None


def _ensure_safe_parents(root: Path, relative: str) -> None:
    """Reject a ledger path reached through a symlinked parent directory."""
    current = root
    for part in relative.split("/")[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SophonError(f"unsafe path {relative!r}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise SophonError(
                f"unsafe path {relative!r}: parent {part!r} is a symlink"
            )
        if not stat.S_ISDIR(info.st_mode):
            return


def _check_state_storage(root: Path, path: Path | None = None) -> None:
    """Refuse metadata paths whose .nadare directory or target is a symlink."""
    state = root / STATE_DIR
    try:
        info = state.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SophonError(f"cannot inspect {STATE_DIR}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise SophonError(f"{STATE_DIR} metadata directory is a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise SophonError(f"{STATE_DIR} metadata path is not a directory")
    if path is not None:
        try:
            target_info = path.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SophonError(f"cannot inspect {path.name}: {exc}") from exc
        if stat.S_ISLNK(target_info.st_mode):
            raise SophonError(f"{path.name} metadata file is a symlink")
        if not stat.S_ISREG(target_info.st_mode):
            raise SophonError(f"{path.name} metadata path is not a regular file")


def _read_ledger(pkg: SophonPackage, root: Path) -> tuple[list[str], str | None]:
    """Read prior paths and raw text, validating metadata before anything is written."""
    ledger = _ledger_path(pkg, root)
    _check_state_storage(root, ledger)
    try:
        raw = ledger.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        raise SophonError(f"cannot read {ledger.name}: {exc}") from exc
    except UnicodeError as exc:
        raise SophonError(f"invalid text in {ledger.name}: {exc}") from exc
    entries: list[str] = []
    for line in raw.splitlines():
        if not line:
            continue
        entries.append(_validate_ledger_entry(line, ledger))
    return entries, raw


@dataclass(frozen=True)
class Ownership:
    """Which files a package's receipt says Nadare installed (#1464).

    ``certain`` is False when the receipt is missing, unreadable, a link, or lists a path that
    is not safe; ``paths`` is then empty and ``reason`` says why. Callers must treat an
    uncertain answer as "anything could be ours" and delete nothing on its strength.
    """

    paths: frozenset[str]
    certain: bool
    reason: str = ""


def owned_files(pkg: SophonPackage, root: Path) -> Ownership:
    """The validated member paths ``pkg``'s receipt in ``root`` records, or why it cannot say.

    The one reader of the receipt outside an install: its format and checks stay here.
    """
    try:
        entries, raw = _read_ledger(pkg, root)
    except SophonError as exc:
        return Ownership(frozenset(), False, str(exc))
    if raw is None:
        return Ownership(frozenset(), False, f"no receipt for {pkg.name}")
    return Ownership(frozenset(entries), True)


def all_owned_files(root: Path) -> Ownership:
    """Every validated path listed by any Sophon receipt in ``root``, or why it cannot say (#1971).

    Reads every ``sophon-*.files`` ledger under :data:`STATE_DIR`. If the state directory
    does not exist, returns an empty certain set; if the state directory or any receipt is
    a symlink, unreadable, or contains an unsafe path, returns ``certain=False`` so callers
    prune nothing.
    """
    state = root / STATE_DIR
    try:
        mode = state.lstat().st_mode
    except FileNotFoundError:
        return Ownership(frozenset(), True)
    except OSError as exc:
        return Ownership(frozenset(), False, f"cannot inspect {STATE_DIR}: {exc}")
    if stat.S_ISLNK(mode):
        return Ownership(frozenset(), False, f"{STATE_DIR} metadata directory is a symlink")
    if not stat.S_ISDIR(mode):
        return Ownership(frozenset(), False, f"{STATE_DIR} metadata path is not a directory")
    try:
        ledgers = sorted(state.glob("sophon-*.files"))
    except OSError as exc:
        return Ownership(frozenset(), False, f"cannot list {STATE_DIR}: {exc}")
    collected: set[str] = set()
    for ledger in ledgers:
        try:
            _check_state_storage(root, ledger)
            raw = ledger.read_text(encoding="utf-8")
            for line in raw.splitlines():
                if line:
                    collected.add(_validate_ledger_entry(line, ledger))
        except (OSError, UnicodeError, SophonError) as exc:
            return Ownership(frozenset(), False, f"cannot read {ledger.name}: {exc}")
    return Ownership(frozenset(collected), True)


def _keep_install_time(ledger: Path, when: float | None) -> None:
    """Give a ledger the time of the install it still speaks for (#2594).

    A file changed after its install is the player's and stays. The ledger's time is that
    install's, so writing it again before an unfinished prune must not make it newer.
    """
    if when is None:
        return
    try:
        os.utime(ledger, (when, when), follow_symlinks=False)
    except OSError:
        log.warning("could not keep the time of %s", ledger, exc_info=True)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` through a temporary file and ``os.replace`` (never the target)."""
    if path.parent.name == STATE_DIR:
        _check_state_storage(path.parent.parent, path)
    atomicfile.write(path, text, make_parent=True)


def _flush(folder: Path) -> None:
    if not atomicfile.sync_filesystem(folder):
        log.warning("could not flush %s to disk before marking it done", folder)


def _superseded_ledgers(pkg: SophonPackage, root: Path) -> list[Path]:
    """Ledgers of earlier versions of ``pkg`` (other names matching ``pkg.supersedes``)."""
    if not pkg.supersedes:
        return []
    state = root / STATE_DIR
    try:
        candidates = sorted(state.glob("sophon-*.files"))
    except OSError:
        return []
    found: list[Path] = []
    for ledger in candidates:
        name = ledger.name[len("sophon-") : -len(".files")]
        if name != pkg.name and re.fullmatch(pkg.supersedes, name):
            found.append(ledger)
    return found


def _other_package_paths(
    root: Path, current_ledger: Path, ignore: frozenset[Path] = frozenset()
) -> set[str] | None:
    """Read sibling package ledgers; return None when ownership is uncertain.

    ``ignore`` holds the ledgers of earlier versions of the package being synced: they own
    nothing once it is installed."""
    state = root / STATE_DIR
    try:
        mode = state.lstat().st_mode
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        return None

    protected: set[str] = set()
    try:
        ledgers = state.glob("sophon-*.files")
        for ledger in ledgers:
            if ledger == current_ledger or ledger in ignore:
                continue
            _check_state_storage(root, ledger)
            raw = ledger.read_text(encoding="utf-8")
            for line in raw.splitlines():
                if line:
                    protected.add(_validate_ledger_entry(line, ledger))
    except (OSError, UnicodeError, SophonError):
        # If another package's ownership data is unreadable, keep every leftover.
        return None
    return protected


def _latest_mtime(ledgers: Iterable[Path]) -> float | None:
    """The newest modification time among existing ledgers, or None when there is none."""
    latest: float | None = None
    for ledger in ledgers:
        try:
            stamp = ledger.stat().st_mtime
        except OSError:
            continue
        if latest is None or stamp > latest:
            latest = stamp
    return latest


def _cleanup_stale_files(
    root: Path,
    previous: list[str],
    current: list[str],
    current_ledger: Path,
    superseded: frozenset[Path] = frozenset(),
    *,
    changed_after: float | None = None,
) -> bool:
    """Remove unowned stale ledger paths, then prune empty directories.

    Returns ``True`` when the cleanup completed, and ``False`` when ownership is
    uncertain (a sibling ledger could not be read) or a stale file could not be
    removed. Callers must keep the union ledger when this returns ``False``.
    """
    protected = _other_package_paths(root, current_ledger, superseded)
    if protected is None:
        return False
    keep = set(current) | protected
    spellings: dict[str, list[str]] = {}
    for name in keep:
        spellings.setdefault(name.lower(), []).append(name)
    complete = True
    parents: set[Path] = set()
    for relative in previous:
        if relative in keep or relative.split("/", 1)[0] == STATE_DIR:
            continue
        try:
            # Re-check at deletion time: a parent may have become a symlink meanwhile.
            _ensure_safe_parents(root, relative)
        except SophonError:
            # The path is still owned by nobody until it can be checked again: keep the
            # union ledger so a later sync retries this stale file.
            complete = False
            continue
        target = root / relative
        try:
            info = target.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            complete = False
            continue
        else:
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                # A directory or device is not a file this ledger installed: keep it and
                # retry from the union ledger rather than delete something unknown.
                complete = False
                continue
            if paths.same_file_as_any(root, info, spellings.get(relative.lower(), ())):
                continue  # a file that stays: only the case of its name changed (#2812)
            if (
                stat.S_ISREG(info.st_mode)
                and changed_after is not None
                and info.st_mtime > changed_after + 1
            ):
                # Someone changed the dropped file after the install: keep it, and let it
                # fall out of the ledger so no later sync looks at it again.
                continue
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # Best effort: one stubborn file must not fail an otherwise good install,
            # but it does mean the prune is incomplete and must be retried later.
            complete = False
            continue
        parents.add(Path(relative).parent)
    for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
        if not parent.parts or parent == Path("."):
            continue
        target = root / parent
        while target != root:
            try:
                _ensure_safe_parents(root, target.relative_to(root).as_posix() + "/.nadare-prune")
                info = target.lstat()
            except (OSError, SophonError):
                break
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                break
            try:
                target.rmdir()  # only succeeds while the directory is empty
            except OSError:
                break
            target = target.parent
    return complete



def _discard_diffs(root: Path) -> None:
    """Release the install's private patch scratch space under the install lock."""
    _check_state_storage(root)
    folder = root / STATE_DIR / LDIFF_DIR
    if not folder.is_symlink() and folder.is_dir():
        clear_scratch(folder)


def retire_packages(root: Path, pattern: str, keep: Iterable[str]) -> list[str]:
    """Remove the installed packages whose names fullmatch ``pattern``; return their names.

    A package in ``keep`` (the plan's own) is never removed. Each removed package's files go,
    except those another installed package's receipt lists and those changed since its
    install; then its receipt and marker go. A receipt that cannot be read, or a cleanup that
    cannot finish, keeps the package for the next sync. Never raises: dropping a voice language
    (#1946) must not fail an otherwise good sync.
    """
    keep_names = set(keep)
    state = root / STATE_DIR
    try:
        _check_state_storage(root)
        candidates = sorted(state.glob("sophon-*.files"))
    except (OSError, SophonError):
        return []
    retiring: dict[str, Path] = {}
    for ledger in candidates:
        name = ledger.name[len("sophon-") : -len(".files")]
        try:
            matched = re.fullmatch(pattern, name)
        except re.error:
            return []
        if matched and name not in keep_names:
            retiring[name] = ledger
    if retiring:
        # The player can drop a cancelled voice pack without installing another.
        try:
            _discard_diffs(root)
        except (OSError, SophonError):
            log.warning("could not remove unused diffs", exc_info=True)
    retired: list[str] = []
    for name, ledger in retiring.items():
        probe = SophonPackage(name, "", "", "", 0)
        try:
            entries, raw = _read_ledger(probe, root)
            changed_after = ledger.stat().st_mtime
        except (OSError, SophonError) as exc:
            log.warning("keeping %s: %s", name, exc)
            continue
        if raw is None:
            continue
        # The other packages being removed protect nothing: their files go as well.
        others = frozenset(path for path in retiring.values() if path != ledger)
        try:
            complete = _cleanup_stale_files(
                root, entries, [], ledger, others, changed_after=changed_after
            )
        except (OSError, SophonError) as exc:
            log.warning("keeping %s: %s", name, exc)
            continue
        if not complete:
            log.info("keeping %s: some of its files could not be removed", name)
            continue
        try:
            ledger.unlink(missing_ok=True)
            _marker_path(probe, root).unlink(missing_ok=True)
        except OSError:
            log.warning("could not remove the receipt of %s", name, exc_info=True)
            continue
        retired.append(name)
    return retired

#: Attempts per request before an error fails the install (the CDN drops a connection now and then).
_ATTEMPTS = 4
#: Attempts to fetch a manifest or a chunk when a CDN edge returns damaged bytes.
_DAMAGED_ATTEMPTS = 3
#: Base backoff in seconds between those attempts.
_DAMAGED_BACKOFF = 0.5
#: Largest manifest body accepted (compressed); a real one is under ~30 MB.
_MAX_MANIFEST_BYTES = 256 << 20
#: Largest decompressed manifest accepted (a manifest is a few MB of paths).
_MAX_MANIFEST_UNPACKED = 64 << 20
#: Sanity caps on sizes a manifest declares: they drive allocations and truncate().
_MAX_CHUNK_BYTES = 256 << 20
_MAX_FILE_BYTES = 64 << 30
#: Fewest seconds between two install progress events (the last one always goes out).
_PROGRESS_INTERVAL = 0.1
#: Most chunks of one file handled by one task (a 1 MB-chunk file of 10 GB is spread over many
#: workers). Small packages get fewer per task: see :func:`_chunks_per_task` (#2217).
_CHUNKS_PER_TASK = 32
#: Tasks per worker a package should give before batches grow past one chunk (#2217).
_TASKS_PER_WORKER = 4


def _chunks_per_task(chunks: int, workers: int) -> int:
    """How many chunks one task takes, so ``workers`` all stay busy (#2217).

    With 32 chunks per task, a package of a few hundred chunks (most ZZZ content and voice
    packages) gave fewer tasks than workers, and the rest sat idle while a few long tasks
    finished one chunk after another. A package gives about :data:`_TASKS_PER_WORKER` tasks
    per worker, one chunk each at the smallest and :data:`_CHUNKS_PER_TASK` at the largest.
    """
    return max(1, min(_CHUNKS_PER_TASK, chunks // (max(1, workers) * _TASKS_PER_WORKER)))


def _fetch_bytes(
    pool: download_module.HttpClientPool, url: str, limit: int, cancel: Any = None
) -> bytes:
    last: BaseException | None = None
    for attempt in range(_ATTEMPTS):
        if cancel is not None:
            cancel.raise_if_cancelled()
        try:
            with pool.open(url, cancel=cancel) as resp:
                if isinstance(resp, download_module.transfer.Response):
                    resp.cancel = cancel
                if resp.status != 200:
                    raise download_module.HTTPStatusError(
                        f"HTTP {resp.status} for {url}",
                        status=resp.status,
                        retry_after=download_module.parse_retry_after(resp.headers.get("Retry-After")),
                        url=url,
                    )
                body = resp.read(limit + 1)
            if len(body) > limit:
                raise SophonError(f"response too large for {url}")
            return body
        except (SophonError, DownloadError, OSError, http.client.HTTPException) as exc:
            last = exc
            if isinstance(exc, download_module.HTTPStatusError) and not (
                download_module.transient_status(exc.status)
            ):
                break
            if attempt + 1 < _ATTEMPTS:
                delay = download_module.usable_retry_after(exc)
                if delay is None:
                    delay = download_module.retry_delay(1.0, attempt + 1)
                download_module.wait(delay, cancel)
                download_module.served_host_pause(exc)
    cause = download_module.scrub_exception(last) if last is not None else None
    raise SophonError(f"cannot download {url}: {last}") from cause


def _unzstd(body: bytes, limit: int, what: str) -> bytes:
    """Decompress one zstd frame, reading at most ``limit`` bytes of output.

    ``ZstdDecompressor.decompress(max_output_size=...)`` only sizes the buffer for a frame that
    does not say how big it is; a frame that declares a content size is allocated in full, so a
    tiny hostile frame could use gigabytes (#863). The stream reader is asked for ``limit + 1``
    bytes, so nothing larger is ever produced.
    """
    reader = _zstd().ZstdDecompressor().stream_reader(io.BytesIO(body))
    out = reader.read(limit + 1)
    if len(out) > limit:
        raise SophonError(f"{what} is larger than the {limit} bytes it may be")
    return out


def _zstd_frame_complete(body: bytes) -> bool:
    """True when ``body`` holds a complete zstd frame (``stream_reader`` ignores premature EOF).

    Call only after :func:`_unzstd` has already proved the frame's output fits within the cap.
    """
    zstd = _zstd()
    obj = zstd.ZstdDecompressor().decompressobj()
    try:
        obj.decompress(body)
    except zstd.ZstdError:
        return False
    return bool(obj.eof)


def _decode_manifest(pkg: SophonPackage, body: bytes) -> list[FileEntry]:
    """Verify and decode one fetched manifest body.

    Raises ``_ManifestDamaged`` for transit corruption (size/md5 mismatch, bad or truncated
    zstd frame, protobuf decode error) so :func:`_load_manifest` can refetch, and plain
    ``SophonError`` for policy rejections (size cap, unsafe path, empty manifest).
    """
    if pkg.manifest_size is not None and len(body) != pkg.manifest_size:
        raise _ManifestDamaged(
            f"size mismatch: got {len(body)} bytes, expected {pkg.manifest_size}"
        )
    zstd = _zstd()
    try:
        raw = _unzstd(body, _MAX_MANIFEST_UNPACKED, f"manifest for {pkg.name}")
    except zstd.ZstdError as exc:
        raise _ManifestDamaged(f"not a valid zstd frame: {exc}") from exc
    if not _zstd_frame_complete(body):
        raise _ManifestDamaged("truncated zstd frame")
    # HoYo's checksum is the MD5 of the unpacked manifest, not of the download (#1938).
    if pkg.manifest_md5 and hashlib.md5(raw).hexdigest().lower() != pkg.manifest_md5.lower():
        raise _ManifestDamaged("checksum mismatch")
    try:
        files = parse_manifest(raw)
    except _ProtobufDecodeError as exc:
        raise _ManifestDamaged(str(exc)) from exc
    if not files and pkg.size > 0:
        # The build says it has data, the manifest lists nothing: applied as the new build,
        # the empty list would prune every file of the install. A package declared empty
        # (size 0) may really be empty.
        raise SophonError(f"the manifest for {pkg.name} lists no files; nothing was changed")
    return files


def _lowered_exclusions(pkg: SophonPackage) -> frozenset[str]:
    """The package's deleted paths, lowercased once for the per-file scans (#1959)."""
    return frozenset(path.lower() for path in pkg.exclude)


def _excluded_path(path: str, lowered: frozenset[str]) -> bool:
    """True when ``path`` contains a path the player deleted in the game (#1959).

    The game's list names a file or a folder, so a manifest entry below that name has to
    be skipped too; the comparison ignores case. A match starts and ends on whole path parts,
    so ``Story/ch2`` never takes ``Story/ch20`` with it. ``lowered`` is precomputed per package.
    """
    if not lowered:
        return False
    low = path.lower()
    if low in lowered:  # the exact path stays a set lookup
        return True
    framed = f"/{low}/"
    return any(f"/{needle}/" in framed for needle in lowered)


def _load_manifest(
    pool: download_module.HttpClientPool, pkg: SophonPackage, cancel: Any = None
) -> list[FileEntry]:
    lowered = _lowered_exclusions(pkg)
    last: _ManifestDamaged | None = None
    for attempt in range(_DAMAGED_ATTEMPTS):
        if cancel is not None:
            cancel.raise_if_cancelled()
        if attempt:
            download_module.wait(download_module.retry_delay(_DAMAGED_BACKOFF, attempt), cancel)
            if cancel is not None:
                cancel.raise_if_cancelled()
        body = _fetch_bytes(pool, pkg.manifest_url, _MAX_MANIFEST_BYTES, cancel)
        try:
            files = _decode_manifest(pkg, body)
        except _ManifestDamaged as exc:
            last = exc
            continue
        if lowered:
            files = [entry for entry in files if not _excluded_path(entry.path, lowered)]
        return files
    raise SophonError(f"manifest for {pkg.name} was damaged in transit ({last})") from last


def _chunk_matches(fh: Any, chunk: ChunkEntry) -> bool:
    """True when the local bytes at ``chunk``'s range have ``chunk.md5``."""
    return _reusable_chunk(fh, chunk) is not None


def _reusable_chunk(fh: Any, chunk: ChunkEntry) -> bytes | None:
    """The local bytes at ``chunk``'s range when they still have ``chunk.md5``, else None."""
    fh.seek(chunk.offset)
    local = fh.read(chunk.size)
    if len(local) != chunk.size or hashlib.md5(local).hexdigest().lower() != chunk.md5.lower():
        return None
    return local


def _verify_chunk_body(chunk: ChunkEntry, body: bytes) -> bytes:
    """Check a compressed chunk body exactly as the network path does, and decompress it."""
    if chunk.cmd5 and hashlib.md5(body).hexdigest().lower() != chunk.cmd5.lower():
        raise SophonError(f"compressed md5 mismatch for chunk {chunk.name!r}")
    try:
        data = _unzstd(body, chunk.size, f"chunk {chunk.name!r}")
    except _zstd().ZstdError as exc:
        raise SophonError(f"cannot decompress chunk {chunk.name!r}: {exc}") from exc
    if len(data) != chunk.size:
        raise SophonError(
            f"chunk {chunk.name!r} decompressed to {len(data)} bytes, expected {chunk.size}"
        )
    if hashlib.md5(data).hexdigest().lower() != chunk.md5.lower():
        raise SophonError(f"md5 mismatch for chunk {chunk.name!r}")
    return data


def _read_cached_chunk(path: Path, chunk: ChunkEntry) -> bytes | None:
    """The decompressed chunk from the cache, or None after dropping a bad cached file.

    A cached file is only trusted after the same checks as a body from the network.
    """
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    try:
        return _verify_chunk_body(chunk, path.read_bytes())
    except (OSError, SophonError):
        try:
            path.unlink()
        except OSError:
            pass
        return None


#: Where the installed version keeps a chunk: md5 -> (path, offset, size) per copy (#1964).
_ChunkIndex = dict[str, list[tuple[str, int, int]]]

#: Opening a copy source never follows a link and never waits on a FIFO.
_SOURCE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def patch_download_bytes(pkg: SophonPackage, root: Path) -> int | None:
    """What updating ``pkg`` from the installed version through its diffs downloads (#1937).

    ``None`` when nothing earlier is installed, there are no diffs from it, the lookup fails, or
    the publisher gives no size: the update then takes the chunk path, which this cannot weigh.
    May ask the patch build, so it is for the background update check, never ``status()``.
    """
    if pkg.patch is None:
        return None
    name = _installed_name(_superseded_ledgers(pkg, root))
    if name is None:
        return None
    try:
        source = pkg.patch(name)
    except Exception:  # noqa: BLE001 - no figure is the safe answer
        log.info("no patch size for %s from %s", pkg.name, name, exc_info=True)
        return None
    if source is None or source.download_bytes <= 0:
        return None
    return source.download_bytes


def _installed_name(superseded: list[Path]) -> str | None:
    """The package name of the newest earlier ledger (``sophon-<name>.files``), if any."""

    def changed_at(ledger: Path) -> float:
        try:
            return ledger.stat().st_mtime
        except OSError:
            return 0.0

    if not superseded:
        return None
    newest = max(superseded, key=changed_at)
    return newest.name[len("sophon-") : -len(".files")]


def _previous_chunks(
    pool: download_module.HttpClientPool,
    pkg: SophonPackage,
    superseded: list[Path],
    cancel: Any,
) -> _ChunkIndex:
    """Where the installed version's chunks are on disk, from its own manifest (#1964).

    Hi3 renames its asset bundles every patch and publishes no diff, so most of an update is
    already on disk under old names. Empty when there is no earlier ledger or its build cannot
    be had: the update then downloads as before, and never fails because of this step.
    """
    name = _installed_name(superseded)
    if pkg.previous is None or name is None:
        return {}
    try:
        old = pkg.previous(name)
        if old is None:
            return {}
        files = _load_manifest(pool, old, cancel)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001 - no reuse is the safe answer
        log.info(
            "no chunk reuse for %s: the %s build is not available", pkg.name, name, exc_info=True
        )
        return {}
    index: _ChunkIndex = {}
    for entry in files:
        for chunk in entry.chunks:
            index.setdefault(chunk.md5.lower(), []).append(
                (entry.path, chunk.offset, chunk.size)
            )
    return index


def _read_moved_chunk(root: Path, chunk: ChunkEntry, index: _ChunkIndex) -> bytes | None:
    """``chunk``'s bytes from where the installed version kept them, when they still check out.

    Only a regular file inside the install is read, and the bytes count only when their md5 is
    the chunk's: a copy the update has already replaced, or one that is damaged, is skipped.
    """
    for path, offset, size in index.get(chunk.md5.lower(), ()):
        if size != chunk.size:
            continue
        try:
            source = _target_path(root, path)
            fd = os.open(source, _SOURCE_FLAGS)
        except (OSError, SophonError):
            continue
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                continue
            data = os.pread(fd, size, offset)
        except OSError:
            continue
        finally:
            os.close(fd)
        if len(data) == size and hashlib.md5(data).hexdigest().lower() == chunk.md5.lower():
            return data
    return None


def chunk_url(pkg: SophonPackage, chunk: Any) -> str:
    """Where one chunk of ``pkg`` is downloaded from.

    The name comes from the manifest; only a plain path segment may reach the URL (P04 F7).
    """
    if not _CHUNK_NAME_RE.fullmatch(chunk.name):
        raise SophonError(f"manifest names a chunk {chunk.name!r} that is not a plain name")
    return f"{pkg.chunk_url}/{chunk.name}{pkg.chunk_suffix}"


def _fetch_checked(
    pool: download_module.HttpClientPool, pkg: SophonPackage, chunk: ChunkEntry, cancel: Any
) -> tuple[bytes, bytes]:
    """``chunk`` from the network, as sent and unpacked. One that arrives damaged is asked
    for again: it must not end a download of tens of GB (#2814)."""
    url = chunk_url(pkg, chunk)
    limit = max(chunk.csize, chunk.size) + (1 << 16)
    attempt = 1
    while True:
        body = _fetch_bytes(pool, url, limit, cancel)
        try:
            return body, _verify_chunk_body(chunk, body)
        except SophonError as exc:
            if attempt >= _DAMAGED_ATTEMPTS:
                raise
            log.info("fetching a chunk again: %s", exc)
        download_module.wait(download_module.retry_delay(_DAMAGED_BACKOFF, attempt), cancel)
        attempt += 1


def _fetch_chunk(
    pool: download_module.HttpClientPool, pkg: SophonPackage, chunk: ChunkEntry, cancel: Any
) -> bytes:
    return _fetch_checked(pool, pkg, chunk, cancel)[1]


def _fetch_chunk_cached(
    pool: download_module.HttpClientPool,
    pkg: SophonPackage,
    chunk: ChunkEntry,
    cancel: Any,
    chunk_cache: Path | None,
) -> bytes:
    """A chunk from the predownload cache when it verifies, else from the network."""
    if chunk_cache is not None and _CHUNK_NAME_RE.fullmatch(chunk.name):
        cached = _read_cached_chunk(chunk_cache / chunk.name, chunk)
        if cached is not None:
            return cached
    return _fetch_chunk(pool, pkg, chunk, cancel)


@download_module.transfer.measured
def sync_package(
    pkg: SophonPackage,
    root: Path,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    workers: int = 4,
    chunk_cache: Path | None = None,
    changed: threading.Event | None = None,
) -> int:
    """Install ``pkg`` into ``root`` and return the blob and chunk bytes transferred.

    ``changed`` is set just before the first file of the install is created or replaced, so a
    failure before that (manifest, local hash scan, disk space) leaves the game as it was (#1826).

    Every sync reloads the manifest and verifies the local chunks even when the
    ``.done`` marker matches; re-sync is also the repair path for damaged files.
    """
    say = emitter(emit)
    if cancel is not None:
        cancel.raise_if_cancelled()

    pool = download_module.HttpClientPool()
    staging_paths: list[Path] = []
    try:
        files = _load_manifest(pool, pkg, cancel)
        lowered = _lowered_exclusions(pkg)
        previous, previous_text = _read_ledger(pkg, root)
        superseded = _superseded_ledgers(pkg, root)
        try:
            for old_ledger in superseded:
                _check_state_storage(root, old_ledger)
                raw_old = old_ledger.read_text(encoding="utf-8")
                lines = [line for line in raw_old.splitlines() if line]
                previous.extend(_validate_ledger_entry(line, old_ledger) for line in lines)
        except (OSError, UnicodeError, SophonError):
            # An unreadable earlier ledger: keep everything it owns, as before.
            superseded = []
        changed_after = _latest_mtime([_ledger_path(pkg, root), *superseded])
        reused = 0
        previous = list(dict.fromkeys(previous))
        if lowered:
            # A file the player deleted in the game is not the sync's to remove either.
            previous = [path for path in previous if not _excluded_path(path, lowered)]
        root.mkdir(parents=True, exist_ok=True)
        total = sum(entry.size for entry in files)
        done = 0
        last_emit = -1
        last_time = 0.0
        lock = threading.Lock()

        def add_progress(amount: int) -> None:
            nonlocal done, last_emit, last_time
            with lock:
                done += amount
                now = time.monotonic()
                if done < total and now - last_time < _PROGRESS_INTERVAL:
                    return
                last_time = now
                current = done
                if current == last_emit:
                    return
                last_emit = current
            download_module._emit_progress(say, "install", current, total)

        def count_reused(amount: int) -> None:
            nonlocal reused
            with lock:
                reused += amount

        matched_chunks: dict[str, set[ChunkEntry]] = {}
        existing: set[str] = set()
        for entry in files:
            target = _target_path(root, entry.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target = _target_path(root, entry.path)
            temporary = _target_path(root, entry.path + ".nadare-new")
            # Stale staging files are owned by this sync path; clean them lazily
            # instead of walking the full install tree on every update.
            if temporary.is_file() or temporary.is_symlink():
                temporary.unlink()
            if target.is_file():
                existing.add(entry.path)

        def inspect_file(entry: FileEntry) -> set[ChunkEntry]:
            target = _target_path(root, entry.path)
            matched: set[ChunkEntry] = set()
            with open(target, "rb") as old_file:
                for chunk in entry.chunks:
                    if cancel is not None:
                        cancel.raise_if_cancelled()  # a scan of tens of GB must stop (#867)
                    if _chunk_matches(old_file, chunk):
                        matched.add(chunk)
            return matched

        # Check installed files concurrently. The matching chunk set is reused
        # below, so changed files do not hash the old bytes a second time.
        inspect_entries = [entry for entry in files if entry.path in existing]
        if inspect_entries:
            inspect_workers = max(1, min(workers, _MAX_WORKERS, len(inspect_entries)))
            with ThreadPoolExecutor(max_workers=inspect_workers) as executor:
                futures = {
                    executor.submit(inspect_file, entry): entry for entry in inspect_entries
                }
                checked = _checking_reporter(say, len(inspect_entries))
                for future in as_completed(futures):
                    entry = futures[future]
                    matched_chunks[entry.path] = future.result()
                    checked()
        if cancel is not None:
            cancel.raise_if_cancelled()

        unchanged: set[str] = set()
        for entry in files:
            if (
                entry.path in existing
                and _target_path(root, entry.path).stat().st_size == entry.size
                and len(matched_chunks[entry.path]) == len(entry.chunks)
            ):
                unchanged.add(entry.path)
                for chunk in entry.chunks:
                    add_progress(chunk.size)

        def needs_download(entry: FileEntry) -> bool:
            matched = matched_chunks.get(entry.path, set())
            for chunk in entry.chunks:
                if chunk in matched:
                    continue
                if cancel is not None:
                    cancel.raise_if_cancelled()
                if chunk_cache is None or not _CHUNK_NAME_RE.fullmatch(chunk.name):
                    return True
                if _read_cached_chunk(chunk_cache / chunk.name, chunk) is None:
                    return True
            return False

        # A predownload can cover just some files, or just their changed chunks.
        fetched = 0
        if superseded and pkg.patch is not None:
            from . import sophon_ldiff

            work = [
                entry for entry in files if entry.path not in unchanged and needs_download(entry)
            ]
            patched, fetched = sophon_ldiff.apply_patches(
                pool,
                pkg,
                _installed_name(superseded),
                root,
                work,
                cancel=cancel,
                changed=changed,
            )
            for entry in work:
                if entry.path in patched:
                    unchanged.add(entry.path)
                    existing.add(entry.path)
                    add_progress(entry.size)
        elif superseded or len(unchanged) < len(files):
            # A new package may need the space held by a cancelled one. Leave it
            # alone while rechecking earlier, already finished packages.
            _discard_diffs(root)
        remaining = any(entry.path not in unchanged for entry in files)
        moved = _previous_chunks(pool, pkg, superseded, cancel) if remaining else {}
        # Start after the manifest lookups. The chunk workers share this meter.
        measurement = download_module.current_transfer()
        before_chunks = measurement.bytes

        def install_chunks(
            entry: FileEntry,
            chunks: tuple[ChunkEntry, ...],
            output_path: Path,
            old_path: Path | None,
            matched: set[ChunkEntry],
            combined: CombinedCancel,
        ) -> None:
            output_relative = entry.path + ".nadare-new" if old_path is not None else entry.path
            output_path = _target_path(root, output_relative)
            if old_path is not None:
                old_path = _target_path(root, entry.path)
            ok = False
            try:
                _write_chunks(output_path, old_path, chunks, matched, combined)
                ok = True
            finally:
                # Each changed file gets a fresh thread pool: hand the connection back so
                # the next file's threads reuse it instead of dialling more (audit 11-30).
                pool.release_thread(reuse=ok)

        def _write_chunks(
            output_path: Path,
            old_path: Path | None,
            chunks: tuple[ChunkEntry, ...],
            matched: set[ChunkEntry],
            combined: CombinedCancel,
        ) -> None:
            with open(output_path, "r+b") as output:
                old_file = open(old_path, "rb") if old_path is not None else None
                try:
                    for chunk in chunks:
                        combined.raise_if_cancelled()
                        data = None
                        if old_file is not None and chunk in matched:
                            # Matched in an earlier scan: check the bytes again now, as the
                            # file may have changed or shrunk since (#2013).
                            data = _reusable_chunk(old_file, chunk)
                        if data is None and moved:
                            # Fresh files are written before any changed file is replaced, so
                            # a renamed file finds its old copy still in place (#1964).
                            data = _read_moved_chunk(root, chunk, moved)
                            if data is not None:
                                count_reused(chunk.size)
                        if data is None:
                            data = _fetch_chunk_cached(
                                pool, pkg, chunk, combined, chunk_cache
                            )
                            combined.raise_if_cancelled()
                        output.seek(chunk.offset)
                        output.write(data)
                        add_progress(chunk.size)
                finally:
                    if old_file is not None:
                        old_file.close()

        def run_tasks(
            task_items: list[
                tuple[FileEntry, tuple[ChunkEntry, ...], Path, Path | None, set[ChunkEntry]]
            ],
        ) -> None:
            if not task_items:
                return
            stop = Cancel()
            combined = CombinedCancel(cancel, stop)
            errors: list[BaseException] = []
            limit = max(1, min(workers, _MAX_WORKERS, len(task_items)))
            with ThreadPoolExecutor(
                initializer=download_module.inherit_transfer,
                initargs=(download_module.current_transfer(),),
                max_workers=limit,
            ) as executor:
                futures = [
                    executor.submit(install_chunks, entry, chunks, output, old, matched, combined)
                    for entry, chunks, output, old, matched in task_items
                ]
                for future in as_completed(futures):
                    try:
                        future.result()
                    except BaseException as exc:  # noqa: BLE001 - re-raised below
                        errors.append(exc)
                        if len(errors) == 1:  # cancelling all queued work once is enough (#562)
                            stop.cancel()
                            for other in futures:
                                other.cancel()
            # A queued task cancelled to stop the rest raises FutureCancelled: that is the user's
            # cancel (or the first failure) taking effect, never an error of its own.
            for exc in errors:
                if not isinstance(exc, Cancelled | FutureCancelled):
                    raise exc
            if errors:
                raise next((e for e in errors if isinstance(e, Cancelled)), Cancelled())

        def batches(entry: FileEntry, size: int) -> list[tuple[ChunkEntry, ...]]:
            return [entry.chunks[i : i + size] for i in range(0, len(entry.chunks), size)]

        # New files can be written in place: there is no old copy to protect,
        # and keeping the final path lets an interrupted first install resume.
        fresh_entries = [entry for entry in files if entry.path not in existing]
        diskspace.check_file_sizes(
            root, ((entry.path, entry.size) for entry in files if entry.path not in unchanged)
        )
        if fresh_entries:
            diskspace.check_space(root, sum(entry.size for entry in fresh_entries))
            diskspace.check_files(root, len(fresh_entries))
        fresh_tasks: list[
            tuple[FileEntry, tuple[ChunkEntry, ...], Path, Path | None, set[ChunkEntry]]
        ] = []
        if fresh_entries and changed is not None:
            changed.set()
        fresh_size = _chunks_per_task(sum(len(entry.chunks) for entry in fresh_entries), workers)
        for entry in fresh_entries:
            target = _target_path(root, entry.path)
            with open(target, "w+b") as fh:
                fh.truncate(entry.size)
            fresh_tasks.extend(
                (entry, chunk_batch, target, None, set())
                for chunk_batch in batches(entry, fresh_size)
            )
        run_tasks(fresh_tasks)

        # Stage one changed existing file at a time. Each file is swapped in as
        # soon as its chunk batches finish, so staging needs at most that file's
        # size in additional disk space.
        for entry in files:
            if entry.path not in existing or entry.path in unchanged:
                continue
            target = _target_path(root, entry.path)
            diskspace.check_space(target.parent, entry.size)
            temporary = _target_path(root, entry.path + ".nadare-new")
            staging_paths.append(temporary)
            with open(temporary, "w+b") as fh:
                fh.truncate(entry.size)
            update_tasks = [
                (entry, chunk_batch, temporary, target, matched_chunks[entry.path])
                for chunk_batch in batches(entry, _chunks_per_task(len(entry.chunks), workers))
            ]
            run_tasks(update_tasks)
            target = _target_path(root, entry.path)
            temporary = _target_path(root, entry.path + ".nadare-new")
            shutil.copymode(target, temporary)
            with open(temporary, "r+b") as fh:
                fh.flush()
                os.fsync(fh.fileno())
            if changed is not None:
                changed.set()
            os.replace(temporary, target)
    finally:
        pool.close()
        for temporary in staging_paths:
            try:
                relative = temporary.relative_to(root).as_posix()
                _target_path(root, relative).unlink(missing_ok=True)
            except (OSError, SophonError):
                pass

    if total:
        download_module._emit_progress(say, "install", total, total)
    if reused:
        log.info("%s: %d bytes copied from the installed version's files", pkg.name, reused)

    current = list(dict.fromkeys(entry.path for entry in files))
    ledger = _ledger_path(pkg, root)
    if cancel is not None:
        cancel.raise_if_cancelled()  # never publish "done" for a package the user cancelled
    marker = _marker_path(pkg, root)
    # Publish the union of the old and new ownership sets before the marker and
    # the best-effort cleanup: if the process dies from here on, the next sync
    # still knows the old paths and can prune them. Only once the prune has run
    # is the ledger narrowed to the new build alone.
    # The files reach the disk before the marker that vouches for them (#2015).
    _flush(root)
    known = set(previous)
    pending = previous + [path for path in current if path not in known]
    _atomic_write_text(ledger, "".join(f"{path}\n" for path in pending))
    _keep_install_time(ledger, changed_after)
    try:
        _atomic_write_text(marker, pkg.manifest_id)
    except BaseException:
        try:
            if previous_text is None:
                ledger.unlink(missing_ok=True)
            else:
                _atomic_write_text(ledger, previous_text)
                _keep_install_time(ledger, changed_after)
        except OSError:
            pass
        raise
    if _cleanup_stale_files(
        root,
        previous,
        current,
        ledger,
        frozenset(superseded),
        changed_after=changed_after,
    ):
        try:
            _atomic_write_text(ledger, "".join(f"{path}\n" for path in current))
        except OSError:
            # The union ledger is safe: the next sync retries the prune.
            log.warning("could not shrink %s after cleanup", ledger, exc_info=True)
    # Otherwise keep the union ledger so the next sync retries the prune.
    # The union ledger now holds every path an earlier version owned, so its own ledger and
    # marker can go either way: a prune that was cut short is retried from the union ledger.
    for old_ledger in superseded:
        for stale in (old_ledger, old_ledger.with_suffix(".done")):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                log.warning("could not remove %s", stale, exc_info=True)
    say(Event("log", f"installed {pkg.name}", data={"sophon": pkg.name}))
    return fetched + measurement.bytes - before_chunks


def _predownload_ready_path(pkg: SophonPackage, cache: Path) -> Path:
    return cache / f"{pkg.name}.ready"


def predownload_ready(pkg: SophonPackage, cache: Path) -> bool:
    """True when ``cache`` holds every chunk of this exact build."""
    try:
        return (
            _predownload_ready_path(pkg, cache).read_text(encoding="utf-8")
            == pkg.manifest_id
        )
    except (OSError, UnicodeError):
        return False


def _needed_chunks(
    files: list[FileEntry], root: Path, cancel: Cancel | None
) -> dict[str, ChunkEntry]:
    """Chunks of ``files`` that the installed files at ``root`` do not already have."""
    needed: dict[str, ChunkEntry] = {}
    for entry in files:
        target = _target_path(root, entry.path)
        if target.is_file():
            with open(target, "rb") as installed:
                for chunk in entry.chunks:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    if not _chunk_matches(installed, chunk):
                        needed.setdefault(chunk.name, chunk)
        else:
            for chunk in entry.chunks:
                needed.setdefault(chunk.name, chunk)
    return needed


def _store_chunk(cache: Path, chunk: ChunkEntry, body: bytes) -> None:
    """Write a verified compressed chunk through ``.part`` and an atomic replace."""
    temporary = cache / f"{chunk.name}.part"
    # The cache is in the game folder and a predownload runs while the game runs: a planted
    # link at the .part name is removed, never followed (audit 11-30 P04 F1, #2015).
    temporary.unlink(missing_ok=True)
    fd = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644
    )
    with os.fdopen(fd, "wb") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temporary, cache / chunk.name)


def predownload_package(
    pkg: SophonPackage,
    root: Path,
    cache: Path,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    workers: int = 4,
) -> int:
    """Fetch the chunks of ``pkg`` the installed game at ``root`` lacks into ``cache``.

    The game is only read, never written: it stays playable while the next version is
    downloaded. The return value is the number of compressed bytes fetched (0 when the
    cache was already complete).
    """
    if cancel is not None:
        cancel.raise_if_cancelled()
    say = emitter(emit)
    pool = download_module.HttpClientPool()
    try:
        files = _load_manifest(pool, pkg, cancel)
        needed = _needed_chunks(files, root, cancel)

        # Validate every name before creating a directory or fetching anything: a chunk name is
        # a file name in the cache, so a hostile one must never reach the filesystem.
        for name in needed:
            if not _CHUNK_NAME_RE.fullmatch(name):
                raise SophonError(f"unsafe chunk name: {name!r}")

        to_fetch: dict[str, ChunkEntry] = {}
        for name, chunk in needed.items():
            if cancel is not None:
                cancel.raise_if_cancelled()  # the cache can hold tens of GB (#2813)
            if _read_cached_chunk(cache / name, chunk) is None:
                to_fetch[name] = chunk

        total = sum(chunk.csize for chunk in to_fetch.values())
        cache.mkdir(parents=True, exist_ok=True)
        diskspace.check_space(cache, total)

        downloaded = 0
        if to_fetch:
            stop = Cancel()
            combined = CombinedCancel(cancel, stop)
            done = 0
            last = -1
            last_time = 0.0
            lock = threading.Lock()

            def add_progress(amount: int) -> None:
                nonlocal done, last, last_time
                with lock:
                    done += amount
                    now = time.monotonic()
                    if done < total and now - last_time < _PROGRESS_INTERVAL:
                        return
                    last_time = now
                    if done == last:
                        return
                    last = done
                    current = done
                download_module._emit_progress(say, "download", current, total)

            def fetch(chunk: ChunkEntry, token: CombinedCancel) -> int:
                token.raise_if_cancelled()
                body, _data = _fetch_checked(pool, pkg, chunk, token)
                token.raise_if_cancelled()
                _store_chunk(cache, chunk, body)
                add_progress(len(body))
                return len(body)

            tasks = list(to_fetch.values())
            limit = max(1, min(workers, _MAX_WORKERS, len(tasks)))
            errors: list[BaseException] = []
            with ThreadPoolExecutor(
                initializer=download_module.inherit_transfer,
                initargs=(download_module.current_transfer(),),
                max_workers=limit,
            ) as executor:
                futures = [executor.submit(fetch, chunk, combined) for chunk in tasks]
                for future in as_completed(futures):
                    try:
                        downloaded += future.result()
                    except BaseException as exc:
                        errors.append(exc)
                        if len(errors) == 1:
                            stop.cancel()
                            for other in futures:
                                other.cancel()
            for exc in errors:
                if not isinstance(exc, Cancelled | FutureCancelled):
                    raise exc
            if errors:
                raise next((e for e in errors if isinstance(e, Cancelled)), Cancelled())
            if total:
                download_module._emit_progress(say, "download", total, total)

        if cancel is not None:
            cancel.raise_if_cancelled()
        _flush(cache)
        _atomic_write_text(_predownload_ready_path(pkg, cache), pkg.manifest_id)
        return downloaded
    finally:
        pool.close()
