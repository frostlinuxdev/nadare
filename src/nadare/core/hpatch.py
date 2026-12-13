# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Apply a standard HDiffPatch single-file patch (``HDIFF13`` or ``HDIFFSF20``).

Publishers ship these as one file: HoYo's ``ldiff``, Tower of Fantasy, NTE, Snowbreak and
Endfield's ``.chk_patch``. A patch is a list of *covers*: each cover takes ``length`` bytes of
the old file from a position it names and adds a byte-wise RLE stream onto them; the bytes
between covers, and whatever the covers leave at the end, come straight out of the patch.

Two layouts are read, both made by HDiffPatch's ``hdiffz``:

* ``HDIFF13`` (``hdiffz [-c-zstd|-c-zlib]``) keeps the cover list, the RLE control stream, the
  RLE code stream and the new data in four sections, each optionally compressed;
* ``HDIFFSF20`` (``hdiffz -SD``) packs covers, RLE and new data into one stream, in steps.

Read from HDiffPatch (MIT, ``libHDiffPatch/HPatch/patch.c``: ``getCompressedDiffInfo``,
``patch_decompress_with_cache``, ``_patch_decompress_cache``, ``_TBytesRle_load_stream``,
``getSingleCompressedDiffInfo``, ``_patch_single_stream_loop``, ``sspatch_covers_nextCover``)
and checked against fixtures made by its own ``hdiffz`` and ``hpatchz``.

The old file is read with seeks, never whole; the new file is written in blocks to a temporary
file beside ``out`` and renamed when it is complete and checked. Every size in the header is
bounded before it is used, so a damaged or lying patch fails before it allocates anything big.
"""

from __future__ import annotations

import hashlib
import io
import os
import stat
import tempfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import krdiff
from .events import Cancel

__all__ = ["HPatchError", "apply", "apply_body"]

BLOCK = 1024 * 1024
#: Upper bounds a well-formed patch never reaches; anything bigger is refused.
MAX_FILE_BYTES = 1 << 40  # a single new or old file
MAX_COVER_BYTES = 512 * 1024 * 1024  # the whole cover list
MAX_STEP_BYTES = 64 * 1024 * 1024  # one step's covers plus add bytes
#: HDiffPatch's own allowance for a step buffer beyond the data it covers.
_STEP_SAFE_LIMIT = 4 * 1024 * 1024


class HPatchError(ValueError):
    """A patch that is damaged, hostile or does not fit the old file it is applied to."""


# ---- reading ---------------------------------------------------------------------------------


def _open_plain(path: Path) -> BinaryIO:
    """Open a regular file for reading without following a link at its last part."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    handle = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise HPatchError(f"{path} is not a regular file")
    return handle


class _ZlibReader:
    """HDiffPatch's zlib stream: one window-bits byte, then raw deflate."""

    def __init__(self, source: BinaryIO) -> None:
        self._source = source
        self._input = b""
        first = source.read(1)
        if len(first) != 1:
            raise HPatchError("the patch ends early")
        bits = first[0] - 256 if first[0] > 127 else first[0]
        try:
            self._zlib = zlib.decompressobj(bits)
        except (ValueError, zlib.error) as exc:
            raise HPatchError(f"the patch's compression setting is damaged: {exc}") from exc

    def read(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            if not self._input:
                self._input = self._source.read(BLOCK)
                if not self._input:
                    break
            before = len(self._input)
            try:
                chunk = self._zlib.decompress(self._input, n - len(out))
            except zlib.error as exc:
                raise HPatchError(f"the patch's stream is damaged: {exc}") from exc
            self._input = self._zlib.unconsumed_tail
            out += chunk
            if not chunk and len(self._input) == before:
                break
        return bytes(out)


class _Section:
    """One declared stream of the patch, read in order and never past its size."""

    def __init__(
        self, path: Path, offset: int, raw: int, comp: int, compression: str
    ) -> None:
        self._file = _open_plain(path)
        try:
            self._file.seek(offset)
            source = krdiff._Limited(self._file, comp or raw)
            if not comp:
                self._reader: BinaryIO = source  # type: ignore[assignment]
            elif compression == "zstd":
                self._reader = krdiff._zstd().ZstdDecompressor().stream_reader(source)
            elif compression == "zlib":
                self._reader = _ZlibReader(source)  # type: ignore[assignment]
            else:
                raise HPatchError("an uncompressed patch has a compressed stream")
        except Exception:
            self._file.close()
            raise
        self._left = raw

    def read(self, n: int) -> bytes:
        if n > self._left:
            raise HPatchError("the patch ends before its new file does")
        out = bytearray()
        while len(out) < n:
            try:
                chunk = self._reader.read(n - len(out))
            except HPatchError:
                raise
            except Exception as exc:  # noqa: BLE001 - zstd raises its own error type
                raise HPatchError(f"the patch's stream is damaged: {exc}") from exc
            if not chunk:
                raise HPatchError("the patch ends early")
            out += chunk
        self._left -= n
        return bytes(out)

    def at_end(self) -> bool:
        if self._left:
            return False
        try:
            return not self._reader.read(1)
        except Exception as exc:  # noqa: BLE001
            raise HPatchError(f"the patch's stream is damaged: {exc}") from exc

    def close(self) -> None:
        self._file.close()


@dataclass(frozen=True)
class _Head:
    kind: str
    compression: str
    new_size: int
    old_size: int
    cover_count: int
    step_mem: int
    body_offset: int
    sections: tuple[tuple[int, int], ...]  # (raw size, compressed size) in file order


def _read_head(f: BinaryIO) -> _Head:
    """Parse the format and body header; ``f`` is left at the first stream."""
    kind = krdiff._delim(f, ord("&"), 10)
    if kind not in ("HDIFF13", "HDIFFSF20"):
        raise HPatchError("not an HDiffPatch single-file patch (no HDIFF13 or HDIFFSF20)")
    compression = krdiff._delim(f, 0, 10)
    if compression not in ("", "zstd", "zlib"):
        raise HPatchError(f"unsupported compression {compression!r}")
    if kind == "HDIFF13":
        new_size, old_size, covers = (krdiff._varint(f) for _ in range(3))
        sections = tuple((krdiff._varint(f), krdiff._varint(f)) for _ in range(4))
        return _Head(kind, compression, new_size, old_size, covers, 0, f.tell(), sections)
    new_size, old_size, covers, step, raw, comp = (krdiff._varint(f) for _ in range(6))
    if comp > raw:
        raise HPatchError("the patch's stream sizes do not fit together")
    if step > min(new_size, raw) + _STEP_SAFE_LIMIT or step > MAX_STEP_BYTES:
        raise HPatchError("the patch's step buffer is larger than allowed")
    return _Head(
        kind, compression, new_size, old_size, covers, step, f.tell(), ((raw, comp),)
    )


def _check_head(head: _Head, patch_size: int) -> None:
    """Refuse sizes that cannot be real before a single byte is read."""
    if max(head.new_size, head.old_size) > MAX_FILE_BYTES:
        raise HPatchError("a file in the patch is larger than allowed")
    total = sum(comp or raw for raw, comp in head.sections)
    if head.body_offset + total != patch_size:
        raise HPatchError("the patch's size does not match its header")
    if head.kind == "HDIFF13":
        cover_raw, cover_comp = head.sections[0]
        if cover_raw > MAX_COVER_BYTES or cover_comp > MAX_COVER_BYTES:
            raise HPatchError("the patch's cover list is larger than allowed")
        if head.cover_count and head.cover_count > cover_raw // 3:
            raise HPatchError("the patch lists more covers than its cover stream holds")
        for raw, _comp in head.sections[1:]:
            if raw > head.new_size:
                raise HPatchError("a patch stream is larger than the new file")
    else:
        raw, _comp = head.sections[0]
        if raw > MAX_FILE_BYTES:
            raise HPatchError("the patch's stream is larger than allowed")


# ---- the byte-wise add -----------------------------------------------------------------------

_TABLES: dict[int, bytes] = {}


def _add_constant(data: bytes, value: int) -> bytes:
    """Add one byte value to every byte of ``data`` (mod 256)."""
    if not value or not data:
        return data
    table = _TABLES.get(value)
    if table is None:
        table = bytes((i + value) & 0xFF for i in range(256))
        _TABLES[value] = table
    return data.translate(table)


def _add(left: bytes, right: bytes) -> bytes:
    """Add two equally long byte strings byte by byte (mod 256), without carries."""
    if not right:
        return left
    first = right[0]
    if right.count(first) == len(right):
        return _add_constant(left, first)
    # One big int holds the bytes little-endian; the low 7 bits of each byte add
    # without carrying into the next one, and the two top bits combine with XOR.
    size = len(left)
    mask7 = int.from_bytes(b"\x7f" * size, "little")
    mask8 = int.from_bytes(b"\x80" * size, "little")
    x = int.from_bytes(left, "little")
    y = int.from_bytes(right, "little")
    low = (x & mask7) + (y & mask7)
    total = (low & mask7) | ((low & mask8) ^ ((x ^ y) & mask8))
    return total.to_bytes(size, "little")


class _Rle:
    """``HDIFF13``'s add stream: a control stream of runs and a stream of bytes."""

    def __init__(self, ctrl: _Section, code: _Section) -> None:
        self._ctrl, self._code = ctrl, code
        self._set_left = 0
        self._set_value = 0
        self._copy_left = 0

    def _fill(self) -> None:
        try:
            first = self._ctrl.read(1)[0]
            length = krdiff._varint(self._ctrl, 2, first) + 1  # type: ignore[arg-type]
        except krdiff.KrDiffError as exc:
            raise HPatchError(str(exc)) from exc
        kind = first >> 6
        if kind == 0:
            self._set_left, self._set_value = length, 0
        elif kind == 1:
            self._set_left, self._set_value = length, 255
        elif kind == 2:
            self._set_value = self._code.read(1)[0]
            self._set_left = length
        else:
            self._copy_left = length

    def add(self, data: bytes) -> bytes:
        """Consume the add bytes for ``data`` and return ``data`` plus them."""
        out = bytearray()
        at = 0
        left = len(data)
        while left:
            if self._set_left:
                take = min(self._set_left, left)
                out += _add_constant(data[at : at + take], self._set_value)
                self._set_left -= take
            elif self._copy_left:
                take = min(self._copy_left, left)
                out += _add(data[at : at + take], self._code.read(take))
                self._copy_left -= take
            else:
                self._fill()
                continue
            at += take
            left -= take
        return bytes(out)

    def skip(self, size: int) -> None:
        """Consume the add bytes for ``size`` output bytes that are not added to."""
        left = size
        while left:
            if self._set_left:
                take = min(self._set_left, left)
                self._set_left -= take
            elif self._copy_left:
                take = min(self._copy_left, left)
                self._code.read(take)
                self._copy_left -= take
            else:
                self._fill()
                continue
            left -= take

    def finished(self) -> bool:
        return (
            self._set_left == 0
            and self._copy_left == 0
            and self._ctrl.at_end()
            and self._code.at_end()
        )


class _Rle0:
    """``HDIFFSF20``'s add stream: a length with nothing added, then a length with bytes."""

    def __init__(self, reader: BinaryIO) -> None:
        self._reader = reader
        self._left = 0
        self._add = False
        self._next_add = False

    def run(self, data: bytes) -> bytes:
        """Consume the add bytes for ``data`` and return ``data`` plus them."""
        out = bytearray()
        at = 0
        left = len(data)
        while left:
            if not self._left:
                try:
                    self._left = krdiff._varint(self._reader)
                except krdiff.KrDiffError as exc:
                    raise HPatchError(str(exc)) from exc
                self._add, self._next_add = self._next_add, not self._next_add
                if not self._left:
                    continue
            take = min(self._left, left)
            chunk = data[at : at + take]
            if self._add:
                add = self._reader.read(take)
                if len(add) != take:
                    raise HPatchError("the patch's add stream runs out")
                chunk = _add(chunk, add)
            out += chunk
            self._left -= take
            at += take
            left -= take
        return bytes(out)


# ---- the output file -------------------------------------------------------------------------


class _Output:
    """The new file being built beside ``out``, renamed when it is complete."""

    def __init__(self, out: Path, cancel: Cancel | None, new_md5: str | None) -> None:
        fd, name = tempfile.mkstemp(dir=out.parent, prefix=out.name + ".", suffix=".part")
        self.path = out
        self.temp = Path(name)
        self._done = False
        self._cancel = cancel
        self._digest = hashlib.md5() if new_md5 is not None else None  # noqa: S324
        self._want_md5 = new_md5.lower() if new_md5 is not None else ""
        self.written = 0
        try:
            os.fchmod(fd, 0o644)
            self._handle = os.fdopen(fd, "w+b")
        except Exception:
            os.close(fd)
            self.temp.unlink(missing_ok=True)
            raise

    def check_cancel(self) -> None:
        if self._cancel is not None:
            self._cancel.raise_if_cancelled()

    def write(self, block: bytes) -> None:
        self._handle.write(block)
        if self._digest is not None:
            self._digest.update(block)
        self.written += len(block)

    def finish(self, new_size: int) -> None:
        self._handle.flush()
        if os.fstat(self._handle.fileno()).st_size != new_size:
            raise HPatchError("the new file is not the size the patch declares")
        if self._digest is not None and self._digest.hexdigest() != self._want_md5:
            raise HPatchError("the new file does not match the patch's md5")
        # On disk before it replaces the live file: a power cut must not leave it empty (#2322).
        os.fsync(self._handle.fileno())
        self._handle.close()
        os.replace(self.temp, self.path)
        self._done = True

    def close(self) -> None:
        try:
            self._handle.close()
        finally:
            if not self._done:
                self.temp.unlink(missing_ok=True)


# ---- applying --------------------------------------------------------------------------------


def _copy_new(
    out: _Output, stream: _Section, skip: Callable[[int], None], size: int
) -> None:
    """Copy ``size`` new bytes from the patch, consuming their (skipped) add bytes."""
    while size:
        out.check_cancel()
        take = min(size, BLOCK)
        block = stream.read(take)
        out.write(block)
        skip(len(block))
        size -= len(block)


def _copy_old(
    out: _Output, old: BinaryIO, add: Callable[[bytes], bytes], pos: int, size: int
) -> None:
    """Copy ``size`` old bytes from ``pos``, adding the RLE stream onto them."""
    while size:
        out.check_cancel()
        take = min(size, BLOCK)
        old.seek(pos)
        chunk = old.read(take)
        if len(chunk) != take:
            raise HPatchError("the old file is shorter than the patch expects")
        out.write(add(chunk))
        pos += take
        size -= take


def _apply_13(
    head: _Head, sections: list[_Section], old: BinaryIO | None, out: _Output
) -> None:
    covers, ctrl, code, data = sections
    rle = _Rle(ctrl, code)
    old_end = 0
    for _ in range(head.cover_count):
        out.check_cancel()
        try:
            first = covers.read(1)[0]
            delta = krdiff._varint(covers, 1, first)  # type: ignore[arg-type]
            gap = krdiff._varint(covers)  # type: ignore[arg-type]
            length = krdiff._varint(covers)  # type: ignore[arg-type]
        except krdiff.KrDiffError as exc:
            raise HPatchError(str(exc)) from exc
        old_pos = old_end - delta if first & 0x80 else old_end + delta
        if gap + length > head.new_size - out.written:
            raise HPatchError("the patch writes past its new file")
        _copy_new(out, data, rle.skip, gap)
        if length:
            if old_pos < 0 or length > head.old_size - old_pos:
                raise HPatchError("the patch reads past its old file")
            assert old is not None
            _copy_old(out, old, rle.add, old_pos, length)
        old_end = old_pos + length
    _copy_new(out, data, rle.skip, head.new_size - out.written)
    if out.written != head.new_size:
        raise HPatchError("the patch did not produce its new file")
    if not (covers.at_end() and data.at_end() and rle.finished()):
        raise HPatchError("the patch's streams do not end where its header says")


def _apply_sf(head: _Head, stream: _Section, old: BinaryIO | None, out: _Output) -> None:
    remaining = head.cover_count
    old_end = 0
    new_end = 0
    while remaining:
        out.check_cancel()
        try:
            cover_size = krdiff._varint(stream)  # type: ignore[arg-type]
            rle_size = krdiff._varint(stream)  # type: ignore[arg-type]
        except krdiff.KrDiffError as exc:
            raise HPatchError(str(exc)) from exc
        if cover_size + rle_size > head.step_mem:
            raise HPatchError("a step is larger than the patch declares")
        step = stream.read(cover_size + rle_size)
        covers = io.BytesIO(step[:cover_size])
        rle = _Rle0(io.BytesIO(step[cover_size:]))
        while covers.tell() < cover_size:
            if remaining <= 0:
                raise HPatchError("the patch has more covers than it declares")
            try:
                first = covers.read(1)[0]
                delta = krdiff._varint(covers, 1, first)  # type: ignore[arg-type]
                gap = krdiff._varint(covers)  # type: ignore[arg-type]
                length = krdiff._varint(covers)  # type: ignore[arg-type]
            except (krdiff.KrDiffError, IndexError) as exc:
                raise HPatchError("the patch's cover list runs out") from exc
            old_pos = old_end - delta if first & 0x80 else old_end + delta
            if gap + length > head.new_size - new_end:
                raise HPatchError("the patch writes past its new file")
            left = gap
            while left:
                out.check_cancel()
                take = min(left, BLOCK)
                out.write(stream.read(take))
                left -= take
            if length:
                if old_pos < 0 or length > head.old_size - old_pos:
                    raise HPatchError("the patch reads past its old file")
                assert old is not None
                _copy_old(out, old, rle.run, old_pos, length)
            elif remaining != 1:
                raise HPatchError("an empty cover before the last one")
            new_end += gap + length
            old_end = old_pos + length
            remaining -= 1
    if new_end != head.new_size or out.written != head.new_size:
        raise HPatchError("the patch did not produce its new file")
    if not stream.at_end():
        raise HPatchError("the patch's stream does not end where its header says")


def apply_body(
    patch: Path,
    body_offset: int,
    old_stream: BinaryIO | None,
    old_size: int,
    out_sink: _Output,
    *,
    expected_new_size: int | None = None,
    cancel: Cancel | None = None,
) -> int:
    """Apply an ``HDIFF13`` or ``HDIFFSF20`` body starting at ``body_offset`` inside ``patch``.

    Reused by directory diffs (:mod:`nadare.core.hdiffsf`): ``old_stream`` is a seekable virtual
    stream of length ``old_size`` and ``out_sink`` provides ``check_cancel()``, ``write(bytes)``
    and ``written``. Returns the number of new bytes written.
    """
    patch = Path(patch)
    try:
        with _open_plain(patch) as f:
            patch_size = os.fstat(f.fileno()).st_size
            if body_offset < 0 or body_offset > patch_size:
                raise HPatchError("the patch's body offset is outside the file")
            f.seek(body_offset)
            head = _read_head(f)
    except krdiff.KrDiffError as exc:
        raise HPatchError(str(exc)) from exc
    _check_head(head, patch_size)
    if head.old_size != old_size:
        raise HPatchError("the old files do not match the patch's declared size")
    if expected_new_size is not None and head.new_size != expected_new_size:
        raise HPatchError("the patch body does not match its file list")
    if head.old_size and old_stream is None:
        raise HPatchError("this patch needs old files (none were given)")

    if cancel is not None:
        cancel.raise_if_cancelled()

    sections: list[_Section] = []
    try:
        offset = head.body_offset
        for raw, comp in head.sections:
            sections.append(_Section(patch, offset, raw, comp, head.compression))
            offset += comp or raw
        if head.kind == "HDIFF13":
            _apply_13(head, sections, old_stream, out_sink)
        else:
            _apply_sf(head, sections[0], old_stream, out_sink)
    finally:
        for section in sections:
            section.close()
    return head.new_size


def apply(
    old: Path | None,
    patch: Path,
    out: Path,
    *,
    new_md5: str | None = None,
    expected_new_size: int | None = None,
    cancel: Cancel | None = None,
) -> Path:
    """Write the new file of ``patch`` to ``out`` and return it.

    ``old`` is the file the patch was made against; ``None`` means an empty old file. The new
    file is built in a temporary file beside ``out`` and only renamed into place when its size
    (and ``new_md5``, when given) checks out. Raises :class:`HPatchError` for a damaged or lying
    patch, or one that does not fit ``old``; nothing is left behind on failure.
    """
    patch, out = Path(patch), Path(out)
    try:
        with _open_plain(patch) as f:
            patch_size = os.fstat(f.fileno()).st_size
            head = _read_head(f)
    except krdiff.KrDiffError as exc:
        raise HPatchError(str(exc)) from exc
    _check_head(head, patch_size)
    if expected_new_size is not None and head.new_size != expected_new_size:
        raise HPatchError("the patch does not match the expected file size")

    if cancel is not None:
        cancel.raise_if_cancelled()

    old_file: BinaryIO | None = None
    if old is not None:
        old_file = _open_plain(Path(old))
        if os.fstat(old_file.fileno()).st_size != head.old_size:
            old_file.close()
            raise HPatchError("the old file is not the one this patch was made for")
    elif head.old_size:
        raise HPatchError("this patch needs an old file (none was given)")

    sections: list[_Section] = []
    target: _Output | None = None
    try:
        offset = head.body_offset
        for raw, comp in head.sections:
            sections.append(_Section(patch, offset, raw, comp, head.compression))
            offset += comp or raw
        target = _Output(out, cancel, new_md5)
        if head.kind == "HDIFF13":
            _apply_13(head, sections, old_file, target)
        else:
            _apply_sf(head, sections[0], old_file, target)
        target.finish(head.new_size)
    finally:
        for section in sections:
            section.close()
        if old_file is not None:
            old_file.close()
        if target is not None:
            target.close()
    return out
