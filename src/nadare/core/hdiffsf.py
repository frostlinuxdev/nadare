# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Unpack an HDiffPatch single-stream directory diff made from an empty folder.

Duet Night Abyss publishes its whole PC client as one ``full_<version>.hdiff``: HDiffPatch's
directory diff (``HDIFF19`` head, :func:`nadare.core.krdiff.read_dir_head`) with a
single-stream body (``HDIFFSF20``, zstd), made against an empty folder. With nothing old to
copy from, the body is a list of covers that all have length 0, and every byte of the new files
comes straight out of the compressed stream, in the order the head lists the files. So a full
install needs no ``hpatchz.exe`` and no publisher launcher: it is a zstd stream cut into files.

Diffs that need old files (``old_size`` > 0, or any cover with a length) are refused: those are
updates, and they are not this module's job.

Read from HDiffPatch (MIT, ``libHDiffPatch/HPatch/patch.c``: ``getSingleCompressedDiffInfo``,
``_patch_single_stream_loop``, ``sspatch_covers_nextCover``) and checked against fixtures made by
its own ``hdiffz -SD -c-zstd``. Everything is bounded by the sizes the head declares; the stream
must end exactly where the head says, with no byte left over.
"""

from __future__ import annotations

import bisect
import contextlib
import hashlib
import io
import os
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import hpatch, krdiff
from .direct_plan import DirDelta
from .events import Cancel
from .krdiff import FileEntry, read_dir_head

__all__ = [
    "HDiffError",
    "Header",
    "apply_dir",
    "dir_delta",
    "extract",
    "read_dir_head",
    "read_header",
]

BLOCK = 1024 * 1024
#: HDiffPatch's own limit on a step buffer beyond the new data's size.
_STEP_SAFE_LIMIT = 1024 * 1024
MAX_STEP_BYTES = 64 * 1024 * 1024


class HDiffError(krdiff.KrDiffError):
    """A full-install diff that is damaged, hostile or needs old files."""


@dataclass(frozen=True)
class Header:
    files: tuple[FileEntry, ...]
    dirs: tuple[str, ...]
    new_size: int
    compression: str
    cover_count: int
    step_mem: int
    raw_size: int
    comp_size: int
    data_offset: int


def read_header(f: BinaryIO) -> Header:
    """Parse the ``HDIFF19`` head and the ``HDIFFSF20`` body header; no data is read."""
    try:
        head = read_dir_head(f, allow_old=False)
        if head.old_size or any(e.size for e in head.old_files):
            raise HDiffError("this diff needs old files; only a full install is supported")
        if krdiff._delim(f, ord("&"), 10) != "HDIFFSF20":
            raise HDiffError("not a single-stream diff (no HDIFFSF20)")
        compression = krdiff._delim(f, 0, 10)
        new_size, old_size, covers, step_mem, raw, comp = (krdiff._varint(f) for _ in range(6))
    except HDiffError:
        raise
    except krdiff.KrDiffError as exc:
        raise HDiffError(str(exc)) from exc
    if compression not in ("zstd", ""):
        raise HDiffError(f"unsupported compression {compression!r}")
    if old_size:
        raise HDiffError("this diff needs old files; only a full install is supported")
    if new_size != head.new_size:
        raise HDiffError("the diff body does not match its file list")
    if comp > raw or (compression and not comp) or (not compression and comp):
        raise HDiffError("the diff's stream sizes do not fit together")
    if step_mem > min(new_size, raw) + _STEP_SAFE_LIMIT or step_mem > MAX_STEP_BYTES:
        raise HDiffError("the diff's step buffer is larger than allowed")
    return Header(
        head.new_files, head.new_dirs, new_size, compression, covers, step_mem, raw, comp, f.tell()
    )


class _Stream:
    """The body's uncompressed stream, exactly ``size`` bytes, refused if it ends early."""

    def __init__(self, f: BinaryIO, header: Header) -> None:
        limited = krdiff._Limited(f, header.comp_size or header.raw_size)
        if header.comp_size:
            self._reader = krdiff._zstd().ZstdDecompressor().stream_reader(limited)
        else:
            self._reader = limited
        self.left = header.raw_size

    def read(self, n: int) -> bytes:
        if n > self.left:
            raise HDiffError("the diff's stream runs out")
        out = bytearray()
        while len(out) < n:
            try:
                chunk = self._reader.read(n - len(out))
            except Exception as exc:  # noqa: BLE001 - zstd raises its own error type
                raise HDiffError(f"the diff's stream is damaged: {exc}") from exc
            if not chunk:
                raise HDiffError("the diff's stream ends early")
            out += chunk
        self.left -= n
        return bytes(out)

    def at_end(self) -> bool:
        if self.left:
            return False
        try:
            return not self._reader.read(1)
        except Exception:  # noqa: BLE001
            return False


def _covers(buf: bytes, state: list[int]) -> list[tuple[int, int, int]]:
    """Decode one step's covers; ``state`` = [last old end, last new end, old pos, new pos, len]."""
    f = io.BytesIO(buf)
    out = []
    while f.tell() < len(buf):
        state[0], state[1] = state[2] + state[4], state[3] + state[4]
        first = krdiff._byte(f)
        delta = krdiff._varint(f, 1, first)
        state[2] = state[0] + delta if not first >> 7 else state[0] - delta
        state[3] = krdiff._varint(f) + state[1]
        state[4] = krdiff._varint(f)
        out.append((state[2], state[3], state[4]))
    return out


def extract(
    patch: str | os.PathLike[str],
    out_root: str | os.PathLike[str],
    *,
    cancel: Cancel | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> list[str]:
    """Write the diff's files into ``out_root``, which must be an empty folder.

    Returns the relative paths of the files written. Raises :class:`HDiffError` when the diff
    is damaged or is not a full install; the caller checks the downloaded diff's own hash.
    """
    if not isinstance(patch, (str, os.PathLike)):
        raise TypeError("patch must be a path")
    patch, out_root = Path(patch), Path(out_root)
    if any(out_root.iterdir()):
        raise HDiffError(f"the output folder is not empty: {out_root}")
    with open(patch, "rb") as f:
        header = read_header(f)
        end = header.data_offset + (header.comp_size or header.raw_size)
        if os.fstat(f.fileno()).st_size != end:
            raise HDiffError("the diff's size does not match its header")
        f.seek(header.data_offset)
        stream = _Stream(f, header)

        for folder in header.dirs:
            (out_root / folder).mkdir(parents=True, exist_ok=True)
        index = -1
        handle: BinaryIO | None = None
        left = 0
        written = 0

        def open_next() -> None:
            nonlocal index, handle, left
            if handle is not None:
                handle.close()
            index += 1
            entry = header.files[index]
            target = out_root / entry.path
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            handle = os.fdopen(fd, "wb")
            left = entry.size

        def copy(amount: int) -> None:
            nonlocal written, left
            while amount:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                while left == 0:
                    if index + 1 >= len(header.files):
                        raise HDiffError("the diff writes past its files")
                    open_next()
                block = stream.read(min(amount, left, BLOCK))
                assert handle is not None
                handle.write(block)
                left -= len(block)
                amount -= len(block)
                written += len(block)
                if progress is not None:
                    progress(written, header.new_size)

        try:
            state = [0, 0, 0, 0, 0]
            remaining = header.cover_count
            while remaining:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                try:
                    cover_size = krdiff._varint(stream)  # type: ignore[arg-type]
                    rle_size = krdiff._varint(stream)  # type: ignore[arg-type]
                except krdiff.KrDiffError as exc:
                    raise HDiffError(str(exc)) from exc
                if cover_size + rle_size > header.step_mem:
                    raise HDiffError("a step is larger than the diff declares")
                step = stream.read(cover_size + rle_size)
                try:
                    covers = _covers(step[:cover_size], state)
                except krdiff.KrDiffError as exc:
                    raise HDiffError(str(exc)) from exc
                if not covers:
                    raise HDiffError("a step has no covers")
                for _old_pos, new_pos, length in covers:
                    if remaining <= 0:
                        raise HDiffError("the diff has more covers than it declares")
                    if new_pos < written or new_pos > header.new_size:
                        raise HDiffError("a cover points outside the new files")
                    copy(new_pos - written)
                    remaining -= 1
                    if length:
                        raise HDiffError(
                            "this diff needs old files; only a full install is supported"
                        )
                    if remaining:
                        raise HDiffError("an empty cover before the last one")
            if written != header.new_size or not stream.at_end():
                raise HDiffError("the diff's stream does not end where its files do")
            # files after the last byte written are the empty ones
            while index + 1 < len(header.files):
                open_next()
                if left:
                    raise HDiffError("the diff ends before its last file")
        finally:
            if handle is not None:
                handle.close()
        if progress is not None and header.new_size == 0:
            progress(0, 0)
    return [entry.path for entry in header.files]


class _Hasher:
    """Streaming checksum for HDiffPatch directory diffs (crc32, adler32, md5)."""

    def __init__(self, kind: str) -> None:
        self._kind = kind
        self._state = 0 if kind == "crc32" else 1 if kind == "adler32" else None
        self._md5 = hashlib.md5() if kind == "md5" else None  # noqa: S324

    @classmethod
    def for_type(cls, kind: str, expected: bytes) -> _Hasher | None:
        if not expected or kind not in ("crc32", "adler32", "md5"):
            return None
        return cls(kind)

    def update(self, data: bytes) -> None:
        if self._kind == "crc32":
            self._state = zlib.crc32(data, self._state or 0) & 0xFFFFFFFF
        elif self._kind == "adler32":
            self._state = zlib.adler32(data, self._state or 1) & 0xFFFFFFFF
        elif self._md5 is not None:
            self._md5.update(data)

    def digest(self) -> bytes:
        if self._kind in ("crc32", "adler32"):
            assert self._state is not None
            return self._state.to_bytes(4, "little")
        assert self._md5 is not None
        return self._md5.digest()


class _ConcatReader:
    """Seekable virtual stream concatenating the patch's old reference files in order."""

    def __init__(self, old_root: Path, rel_paths: tuple[str, ...]) -> None:
        self._handles: list[BinaryIO] = []
        self._starts: list[int] = []
        self._ends: list[int] = []
        self.total = 0
        self._pos = 0
        try:
            for rel in rel_paths:
                handle = hpatch._open_plain(old_root / rel)
                size = os.fstat(handle.fileno()).st_size
                self._handles.append(handle)
                self._starts.append(self.total)
                self.total += size
                self._ends.append(self.total)
        except Exception:
            self.close()
            raise

    def verify_checksum(
        self, kind: str, expected: bytes, cancel: Cancel | None = None
    ) -> None:
        hasher = _Hasher.for_type(kind, expected)
        if hasher is None:
            return
        for handle in self._handles:
            handle.seek(0)
            while True:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                chunk = handle.read(BLOCK)
                if not chunk:
                    break
                hasher.update(chunk)
        if hasher.digest() != expected:
            raise HDiffError("the old files do not match the patch's checksum")

    def seek(self, pos: int) -> int:
        if pos < 0 or pos > self.total:
            raise HDiffError("the patch reads outside the old files")
        self._pos = pos
        return pos

    def read(self, n: int) -> bytes:
        if n <= 0:
            return b""
        out = bytearray()
        while len(out) < n and self._pos < self.total:
            idx = bisect.bisect_right(self._ends, self._pos)
            if idx >= len(self._handles):
                break
            handle = self._handles[idx]
            offset = self._pos - self._starts[idx]
            avail = self._ends[idx] - self._pos
            handle.seek(offset)
            chunk = handle.read(min(n - len(out), avail))
            if not chunk:
                raise HDiffError("an old file is shorter than the patch expects")
            out += chunk
            self._pos += len(chunk)
        return bytes(out)

    def close(self) -> None:
        for handle in self._handles:
            handle.close()
        self._handles.clear()


class _DirOutput:
    """Output sink for :func:`hpatch.apply_body` that cuts the new stream into files."""

    def __init__(
        self,
        out_root: Path,
        files: tuple[FileEntry, ...],
        *,
        cancel: Cancel | None,
        hasher: _Hasher | None,
        progress: Callable[[int, int], None] | None,
        progress_base: int,
        progress_total: int,
    ) -> None:
        self._root = out_root
        self._files = files
        self._cancel = cancel
        self._hasher = hasher
        self._progress = progress
        self._progress_base = progress_base
        self._progress_total = progress_total
        self._index = -1
        self._handle: BinaryIO | None = None
        self._left = 0
        self.written = 0

    def check_cancel(self) -> None:
        if self._cancel is not None:
            self._cancel.raise_if_cancelled()

    def _open_next(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        self._index += 1
        entry = self._files[self._index]
        target = self._root / entry.path
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        self._handle = os.fdopen(fd, "wb")
        self._left = entry.size

    def write(self, block: bytes) -> None:
        if not block:
            return
        if self._hasher is not None:
            self._hasher.update(block)
        view = memoryview(block)
        pos = 0
        while pos < len(view):
            while self._left == 0:
                if self._index + 1 >= len(self._files):
                    raise HDiffError("the patch writes past its new files")
                self._open_next()
            take = min(self._left, len(view) - pos)
            assert self._handle is not None
            self._handle.write(view[pos : pos + take])
            self._left -= take
            pos += take
            self.written += take
        if self._progress is not None:
            self._progress(self._progress_base + self.written, self._progress_total)

    def finish(self, expected_size: int, expected_checksum: bytes) -> None:
        if self.written != expected_size:
            raise HDiffError("the patch did not produce its new files")
        if self._left != 0:
            raise HDiffError("the patch ends before its last file")
        while self._index + 1 < len(self._files):
            self._open_next()
            if self._left:
                raise HDiffError("the patch ends before its last file")
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        if self._hasher is not None and self._hasher.digest() != expected_checksum:
            raise HDiffError("the patched files do not match the patch's checksum")

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


def old_files(patch: str | os.PathLike[str]) -> tuple[str, ...]:
    """The installed files a directory diff needs: those it builds new files from, and those
    that are the same in both versions."""
    head = _dir_head(patch)
    same = (old_rel for _, old_rel in head.same_file_pairs)
    return tuple(dict.fromkeys((*head.old_ref_paths, *same)))


def dir_delta(patch: str | os.PathLike[str] | bytes) -> DirDelta:
    """What a directory diff writes; ``bytes`` may be only the start of the patch (#2888)."""
    head = _dir_head(patch)
    return DirDelta(
        new_size=head.new_size,
        moved=tuple(old_rel for new_rel, old_rel in head.same_file_pairs if new_rel != old_rel),
    )


def _dir_head(patch: str | os.PathLike[str] | bytes) -> krdiff.DirHead:
    try:
        source = io.BytesIO(patch) if isinstance(patch, bytes) else hpatch._open_plain(Path(patch))
        with source as f:
            return read_dir_head(f, allow_old=True, vanilla=True)
    except (krdiff.KrDiffError, hpatch.HPatchError) as exc:
        raise HDiffError(str(exc)) from exc


def apply_dir(
    patch: str | os.PathLike[str],
    old_root: str | os.PathLike[str],
    out_root: str | os.PathLike[str],
    *,
    cancel: Cancel | None = None,
    progress: Callable[[int, int], None] | None = None,
    in_place: bool = False,
) -> list[str]:
    """Apply a vanilla HDiffPatch directory diff (``HDIFF19`` + ``HDIFFSF20``/``HDIFF13``).

    Reads old files from ``old_root`` (never modifying it) and writes the new tree into the
    empty folder ``out_root``. Returns the relative paths of every file written (both patched
    and copied via ``sameFilePairs``).

    ``in_place``: ``out_root`` is going to be merged over ``old_root``, so a file that is the
    same in both versions and keeps its path is checked but not copied (#2888). It is still in
    the returned list, because it belongs to the new version.
    """
    if not isinstance(patch, (str, os.PathLike)):
        raise TypeError("patch must be a path")
    patch_path, old_dir, out_dir = Path(patch), Path(old_root), Path(out_root)
    if any(out_dir.iterdir()):
        raise HDiffError(f"the output folder is not empty: {out_dir}")

    try:
        with hpatch._open_plain(patch_path) as f:
            head = read_dir_head(f, allow_old=True, vanilla=True)
            body_offset = f.tell()
    except (krdiff.KrDiffError, hpatch.HPatchError) as exc:
        raise HDiffError(str(exc)) from exc

    total_bytes = head.new_size + head.same_file_size  # a file left in place counts as read
    old_stream: _ConcatReader | None = None
    out_sink: _DirOutput | None = None
    try:
        old_stream = _ConcatReader(old_dir, head.old_ref_paths)
        if old_stream.total != head.old_size:
            raise HDiffError("the old files do not match the patch's declared size")
        old_stream.verify_checksum(head.checksum_type, head.checksum_old_ref, cancel=cancel)

        for folder in head.new_dirs:
            (out_dir / folder).mkdir(parents=True, exist_ok=True)

        # Copy unchanged/moved files listed in sameFilePairs.
        copied = 0
        copy_hasher = _Hasher.for_type(head.checksum_type, head.checksum_copy_file)
        for new_rel, old_rel in head.same_file_pairs:
            if cancel is not None:
                cancel.raise_if_cancelled()
            stays = in_place and new_rel == old_rel
            with hpatch._open_plain(old_dir / old_rel) as src, contextlib.ExitStack() as opened:
                dst: BinaryIO | None = None
                if stays and copy_hasher is None:
                    # Nothing to compare the contents with: the size is all there is to check.
                    copied += os.fstat(src.fileno()).st_size
                    if progress is not None:
                        progress(copied, total_bytes)
                    continue
                if not stays:
                    target = out_dir / new_rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(
                        target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644
                    )
                    dst = opened.enter_context(os.fdopen(fd, "wb"))
                while True:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    chunk = src.read(BLOCK)
                    if not chunk:
                        break
                    if dst is not None:
                        dst.write(chunk)
                    if copy_hasher is not None:
                        copy_hasher.update(chunk)
                    copied += len(chunk)
                    if progress is not None:
                        progress(copied, total_bytes)
        if copied != head.same_file_size:
            raise HDiffError("the copied old files do not match the patch's declared size")
        if copy_hasher is not None and copy_hasher.digest() != head.checksum_copy_file:
            raise HDiffError("the copied old files do not match the patch's checksum")

        new_hasher = _Hasher.for_type(head.checksum_type, head.checksum_new_ref)
        out_sink = _DirOutput(
            out_dir,
            head.new_files,
            cancel=cancel,
            hasher=new_hasher,
            progress=progress,
            progress_base=copied,
            progress_total=total_bytes,
        )
        hpatch.apply_body(
            patch_path,
            body_offset,
            old_stream if head.old_size else None,
            head.old_size,
            out_sink,  # type: ignore[arg-type]
            expected_new_size=head.new_size,
            cancel=cancel,
        )
        out_sink.finish(head.new_size, head.checksum_new_ref)
    except HDiffError:
        raise
    except (krdiff.KrDiffError, hpatch.HPatchError) as exc:
        raise HDiffError(str(exc)) from exc
    finally:
        if old_stream is not None:
            old_stream.close()
        if out_sink is not None:
            out_sink.close()

    if progress is not None and total_bytes == 0:
        progress(0, 0)
    return [entry.path for entry in head.new_files] + [
        new_rel for new_rel, _ in head.same_file_pairs
    ]
