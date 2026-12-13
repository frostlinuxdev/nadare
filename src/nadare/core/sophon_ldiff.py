# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Sophon updates from the publisher's per-file diffs (#1937).

Genshin, Star Rail and ZZZ publish, beside each chunk build, a patch build for the versions in
the branch's ``diff_tags``. Its manifest lists every file of the new version and, per earlier
version, a slice of a shared diff blob: an HDiffPatch ``HDIFF13`` patch against an old file
(which may have another name), or for a new file either the file itself or a patch from
nothing. Applying those slices downloads the diffs instead of every changed chunk.

The patch manifest is a protobuf; the field numbers read here are those the publisher's own
replies use:

- manifest: 1 = file (repeated), 2 = deletions per version, 3 = patch mode
- file: 1 = path, 2 = size, 3 = md5, 4 = diff (repeated)
- diff: 1 = earlier version, 2 = slice
- slice: 1 = blob id, 4 = blob size, 5 = blob md5, 6 = offset, 7 = length, 8 = old name,
  9 = old size, 10 = old md5

Every file is checked against the chunk manifest's size and md5 before it replaces anything;
one that a diff cannot produce is left to the chunk path, and any failure of the patch build
as a whole leaves the update exactly as it was without it.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
import tempfile
import threading
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import diskspace, hpatch
from . import download as download_module
from .events import Cancelled
from .sophon import (
    _CHUNK_NAME_RE,
    _MAX_MANIFEST_BYTES,
    _MAX_MANIFEST_UNPACKED,
    LDIFF_DIR,
    STATE_DIR,
    FileEntry,
    PatchSource,
    SophonError,
    SophonPackage,
    _check_state_storage,
    _discard_diffs,
    _fetch_bytes,
    _read_fields,
    _safe_relative_path,
    _string,
    _target_path,
    _unzstd,
    _zstd_frame_complete,
)

log = logging.getLogger(__name__)

#: A new file with no old name is the slice itself in these modes; in mode 2 it is a patch
#: from nothing.
_COPY_MODES = (0, 1)
_PATCH_FROM_NOTHING = 2
_COPY_BLOCK = 1 << 20


@dataclass(frozen=True)
class _Slice:
    blob: str
    blob_size: int
    blob_md5: str
    offset: int
    length: int
    old_name: str
    old_size: int
    old_md5: str


@dataclass(frozen=True)
class _PatchFile:
    path: str
    size: int
    md5: str
    diffs: dict[str, _Slice]


def _int(value: Any, label: str) -> int:
    if not isinstance(value, int) or value < 0:
        raise SophonError(f"patch manifest {label} is not a size")
    return value


def _parse_slice(data: bytes) -> _Slice:
    values: dict[int, Any] = {}
    for number, _wire, value in _read_fields(data):
        values.setdefault(number, value)
    blob = _string(values.get(1, b""), "diff blob id")
    if not _CHUNK_NAME_RE.fullmatch(blob):
        raise SophonError(f"unsafe diff blob id: {blob!r}")
    old_name = _string(values.get(8, b""), "diff old file")
    if old_name:
        old_name = _safe_relative_path(old_name)
    found = _Slice(
        blob=blob,
        blob_size=_int(values.get(4, 0), "blob size"),
        blob_md5=_string(values.get(5, b""), "blob md5").lower(),
        offset=_int(values.get(6, 0), "diff offset"),
        length=_int(values.get(7, 0), "diff length"),
        old_name=old_name,
        old_size=_int(values.get(9, 0), "old size"),
        old_md5=_string(values.get(10, b""), "old file md5").lower(),
    )
    if found.offset + found.length > found.blob_size:
        raise SophonError(f"diff slice runs past the end of blob {blob}")
    return found


def _parse_file(data: bytes) -> _PatchFile:
    path = ""
    size = 0
    digest = ""
    diffs: dict[str, _Slice] = {}
    for number, _wire, value in _read_fields(data):
        if number == 1:
            path = _safe_relative_path(_string(value, "patch file path"))
        elif number == 2:
            size = _int(value, "file size")
        elif number == 3:
            digest = _string(value, "file md5").lower()
        elif number == 4:
            tag = ""
            piece: bytes | None = None
            for inner, _w, item in _read_fields(value):
                if inner == 1:
                    tag = _string(item, "diff version")
                elif inner == 2:
                    piece = item
            if tag and piece is not None:
                diffs.setdefault(tag, _parse_slice(piece))
    if not path:
        raise SophonError("patch manifest file has no path")
    return _PatchFile(path, size, digest, diffs)


def parse_patch_manifest(data: bytes) -> tuple[int, dict[str, _PatchFile]]:
    """``(patch mode, files by path)`` of an unpacked patch manifest."""
    mode = 0
    files: dict[str, _PatchFile] = {}
    for number, _wire, value in _read_fields(data):
        if number == 1:
            entry = _parse_file(value)
            files.setdefault(entry.path, entry)
        elif number == 3:
            mode = _int(value, "patch mode")
    return mode, files


def _load(pool: Any, source: PatchSource, cancel: Any) -> tuple[int, dict[str, _PatchFile]]:
    body = _fetch_bytes(pool, source.manifest_url, _MAX_MANIFEST_BYTES, cancel)
    raw = _unzstd(body, _MAX_MANIFEST_UNPACKED, "patch manifest")
    if not _zstd_frame_complete(body):
        raise SophonError("patch manifest is a truncated zstd frame")
    if source.manifest_md5 and hashlib.md5(raw).hexdigest() != source.manifest_md5.lower():
        raise SophonError("patch manifest checksum mismatch")
    return parse_patch_manifest(raw)


@dataclass
class _Work:
    entry: FileEntry
    diff: _Slice


def _regular_size(root: Path, relative: str) -> int | None:
    """The size of ``relative`` when it is a regular file inside the install (no links)."""
    try:
        info = _target_path(root, relative).lstat()
    except (OSError, SophonError):
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def _plan(
    root: Path,
    mode: int,
    files: dict[str, _PatchFile],
    work: Iterable[FileEntry],
    tag: str,
    cancel: Any,
) -> list[_Work]:
    planned: list[_Work] = []
    for entry in work:
        found = files.get(entry.path)
        if found is None or found.size != entry.size or found.md5 != entry.md5.lower():
            continue  # not this build's file: the chunk path has it
        diff = found.diffs.get(tag)
        if diff is None:
            continue
        if diff.old_name:
            if _regular_size(root, diff.old_name) != diff.old_size:
                continue
            old = _target_path(root, diff.old_name)
            if diff.old_md5 and _file_md5(old, cancel) != diff.old_md5:
                continue
        elif mode in _COPY_MODES:
            if diff.length != entry.size:
                continue
        elif mode != _PATCH_FROM_NOTHING:
            continue
        planned.append(_Work(entry, diff))
    return planned


def _file_md5(path: Path, cancel: Any) -> str:
    return download_module.hash_file(path, ("md5",), cancel=cancel)["md5"]


def _missing_blobs(
    folder: Path, blobs: dict[str, tuple[int, str]], cancel: Any
) -> tuple[dict[str, tuple[int, str]], int]:
    """Keep verified blobs and resumable downloads. Return missing blobs and bytes."""
    missing = blobs.copy()
    partial: dict[str, int] = {}
    for path in folder.iterdir():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            path.unlink()
            continue
        if path.name in blobs:
            size, digest = blobs[path.name]
            if info.st_size == size and _file_md5(path, cancel) == digest:
                del missing[path.name]
                continue
        # Let download() resume its own spans. Credit only the contiguous part,
        # since a different range layout can require starting the spans over.
        blob, marker, suffix = path.name.rpartition(".part")
        if marker and blob in blobs:
            if not suffix and info.st_size <= blobs[blob][0]:
                partial[blob] = info.st_size
                continue
            if suffix.startswith(("-", ".ranges.")):
                continue
        path.unlink()
    need = sum(size - partial.get(blob, 0) for blob, (size, _) in missing.items())
    return missing, need


def _fetch_blobs(
    pool: Any,
    source: PatchSource,
    folder: Path,
    blobs: dict[str, tuple[int, str]],
    cancel: Any,
) -> set[str]:
    """Download missing blobs and return the ids that check out."""
    ready: set[str] = set()
    for blob, (size, digest) in blobs.items():
        dest = folder / blob
        try:
            url = f"{source.diff_url}/{blob}{source.diff_suffix}"
            download_module.download(url, dest, expected_size=size, cancel=cancel, pool=pool)
            if _file_md5(dest, cancel) == digest:
                ready.add(blob)
                continue
            log.warning("diff blob %s does not match its md5", blob)
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001 - its files take the chunk path
            log.warning("could not download diff blob %s", blob, exc_info=True)
        dest.unlink(missing_ok=True)
    return ready


def _cut(blob: Path, diff: _Slice, folder: Path, cancel: Any) -> Path:
    """Copy ``diff``'s bytes out of ``blob`` into a file of their own."""
    fd, name = tempfile.mkstemp(dir=folder, prefix="slice.", suffix=".part")
    try:
        with open(blob, "rb") as src, os.fdopen(fd, "wb") as out:
            src.seek(diff.offset)
            left = diff.length
            while left:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                block = src.read(min(left, _COPY_BLOCK))
                if not block:
                    raise SophonError(f"diff blob {diff.blob} is shorter than its slices")
                out.write(block)
                left -= len(block)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _build(root: Path, item: _Work, mode: int, folder: Path, staged: Path, cancel: Any) -> None:
    """Write ``item``'s new file to ``staged``, checked against its size and md5."""
    piece = _cut(folder / item.diff.blob, item.diff, folder, cancel)
    try:
        if item.diff.old_name:
            old: Path | None = _target_path(root, item.diff.old_name)
            if _regular_size(root, item.diff.old_name) != item.diff.old_size:
                raise SophonError(f"{item.diff.old_name} changed before it was patched")
        elif mode in _COPY_MODES:
            old = None
            if _file_md5(piece, cancel) != item.entry.md5.lower():
                raise SophonError(f"new file {item.entry.path} does not match its md5")
            os.chmod(piece, 0o644)
            os.replace(piece, staged)
            return
        else:
            old = None
        hpatch.apply(
            old,
            piece,
            staged,
            new_md5=item.entry.md5,
            expected_new_size=item.entry.size,
            cancel=cancel,
        )
        if staged.stat().st_size != item.entry.size:
            raise SophonError(f"patched {item.entry.path} is not the size the build says")
    finally:
        piece.unlink(missing_ok=True)


def _phase_room(source: Any, items: list[_Work], missing: dict[str, tuple[int, str]]) -> int:
    """Room past the blobs themselves: the range join or the staged outputs, whichever is larger."""
    joins = (
        download_module.join_room(f"{source.diff_url}/{blob}{source.diff_suffix}", size)
        for blob, (size, _) in missing.items()
    )
    staging = sum(item.entry.size for item in items) + max(item.diff.length for item in items)
    return max(staging, max(joins, default=0))


def prepare(
    pool: Any, pkg: SophonPackage, installed: str | None, root: Path, work: list[FileEntry],
    cancel: Any = None,
) -> tuple[Any, list[_Work]]:
    """Resolve the diff list without downloading any blob, for a space estimate (#2375)."""
    if pkg.patch is None or installed is None or not work:
        return None, []
    source = pkg.patch(installed)
    if source is None:
        return None, []
    mode, files = _load(pool, source, cancel)
    return source, _plan(root, mode, files, work, source.tag, cancel)


def peak_bytes(source: Any, items: list[_Work]) -> int:
    """Worst case of apply_patches' own check: every blob still to fetch (#2375)."""
    if source is None or not items:
        return 0
    blobs = {item.diff.blob: (item.diff.blob_size, item.diff.blob_md5) for item in items}
    return sum(size for size, _ in blobs.values()) + _phase_room(source, items, blobs)


def apply_patches(
    pool: Any,
    pkg: SophonPackage,
    installed: str | None,
    root: Path,
    work: list[FileEntry],
    *,
    cancel: Any = None,
    changed: threading.Event | None = None,
) -> tuple[set[str], int]:
    """Return verified placements and transferred blob bytes, leaving the rest to chunks."""
    _check_state_storage(root)
    folder = root / STATE_DIR / LDIFF_DIR
    if folder.is_symlink():
        raise SophonError(f"{STATE_DIR}/{LDIFF_DIR} is not a folder")

    done: set[str] = set()
    fetched = 0
    keep = False
    try:
        if pkg.patch is None or installed is None or not work:
            return done, 0
        try:
            source = pkg.patch(installed)
            if source is None:
                return done, 0
            mode, files = _load(pool, source, cancel)
            items = _plan(root, mode, files, work, source.tag, cancel)
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001 - no diffs is the safe answer
            log.info("no diffs for %s from %s", pkg.name, installed, exc_info=True)
            return done, 0
        if not items:
            return done, 0

        _check_state_storage(root)
        folder.mkdir(exist_ok=True)
        if folder.is_symlink() or not folder.is_dir():
            raise SophonError(f"{STATE_DIR}/{LDIFF_DIR} is not a folder")
        blobs = {item.diff.blob: (item.diff.blob_size, item.diff.blob_md5) for item in items}
        missing, need = _missing_blobs(folder, blobs, cancel)
        # The range join and patch staging happen in different phases. Existing files
        # and retained blobs already occupy space on the volume.
        diskspace.check_space(folder, need + _phase_room(source, items, missing))

        meter = download_module.current_transfer()
        before = meter.bytes
        try:
            ready = blobs.keys() - missing.keys()
            ready.update(_fetch_blobs(pool, source, folder, missing, cancel))
        finally:
            fetched = meter.bytes - before
        items = [item for item in items if item.diff.blob in ready]
        _patch_all(root, items, mode, folder, cancel, changed, done)
    except Cancelled:
        keep = True  # the retry can reuse completed blobs
        raise
    except SophonError:
        raise  # unsafe install or state path
    except Exception:  # noqa: BLE001 - verified placements stand, chunks finish the rest
        log.info("finishing %s with chunks", pkg.name, exc_info=True)
    finally:
        if not keep:
            _discard_diffs(root)
    if done:
        log.info("%s: %d files updated from diffs", pkg.name, len(done))
    return done, fetched


def _patch_all(
    root: Path,
    items: list[_Work],
    mode: int,
    folder: Path,
    cancel: Any,
    changed: threading.Event | None,
    done: set[str],
) -> None:
    # An old file can feed another file's diff and be replaced itself: a new file is only moved
    # into place once no diff still to run reads the path it replaces.
    readers = Counter(item.diff.old_name for item in items if item.diff.old_name)
    waiting: dict[str, Path] = {}

    def place(path: str) -> None:
        target = _target_path(root, path)
        staged = waiting.pop(path)
        _check_state_storage(root, staged)
        if folder.is_symlink():
            raise SophonError(f"{STATE_DIR}/{LDIFF_DIR} is not a folder")
        if target.is_file():
            shutil.copymode(target, staged)
        with open(staged, "r+b") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        if changed is not None:
            changed.set()
        os.replace(staged, target)
        done.add(path)

    for index, item in enumerate(items):
        path = item.entry.path
        if cancel is not None:
            cancel.raise_if_cancelled()
        target = _target_path(root, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Keep hpatch's random temporary outputs inside our private scratch directory.
        # A retry can clean them without guessing ownership from names in the game tree.
        staged = folder / f".{index}.nadare-new"
        try:
            _build(root, item, mode, folder, staged, cancel)
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001 - this file takes the chunk path
            log.warning("diff for %s did not apply", path, exc_info=True)
            staged.unlink(missing_ok=True)
        else:
            waiting[path] = staged
        if item.diff.old_name:
            readers[item.diff.old_name] -= 1
        for ready_path in [p for p in waiting if readers[p] <= 0]:
            place(ready_path)
