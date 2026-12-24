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

import functools
import hashlib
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
_READ_AHEAD = 128 * 1024  # how much of a stream is unpacked at a time
_MAX_NUMBER = 11  # the longest number in a patch, in bytes
_COVER_BATCH = 4096  # covers read before the first of them is applied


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
            # Without input left this still gives what the unpacker holds back.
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
        self.left = raw

    def read(self, n: int) -> bytes:
        if n > self.left:
            raise HPatchError("the patch ends before its new file does")
        out = bytearray()
        while len(out) < n:
            try:
                chunk = self._reader.read(n - len(out))
            except (HPatchError, OSError):
                raise
            except Exception as exc:  # noqa: BLE001 - zstd raises its own error type
                raise HPatchError(f"the patch's stream is damaged: {exc}") from exc
            if not chunk:
                raise HPatchError("the patch ends early")
            out += chunk
        self.left -= n
        return bytes(out)

    def at_end(self) -> bool:
        if self.left:
            return False
        try:
            return not self._reader.read(1)
        except (HPatchError, OSError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise HPatchError(f"the patch's stream is damaged: {exc}") from exc

    def close(self) -> None:
        self._file.close()


class _Buffered:
    """A section read through ``buf``, so a loop can take small numbers from it directly.

    A caller that reads ``buf`` itself starts at ``at`` and stores where it stopped.
    """

    def __init__(self, section: _Section) -> None:
        self._section = section
        self.buf = b""
        self.at = 0

    def fill(self, need: int) -> bool:
        """Have ``need`` bytes in ``buf``; false when the section ends before that."""
        have = len(self.buf) - self.at
        if have < need and self._section.left:
            more = self._section.read(min(self._section.left, max(need - have, _READ_AHEAD)))
            self.buf = self.buf[self.at :] + more
            self.at = 0
            have = len(self.buf)
        return have >= need

    def read(self, n: int) -> bytes:
        at = self.at
        end = at + n
        if end <= len(self.buf):
            self.at = end
            return self.buf[at:end]
        if n < _READ_AHEAD and self.fill(n):
            self.at = n
            return self.buf[:n]
        head = self.buf[at:]
        self.buf, self.at = b"", 0
        return head + self._section.read(n - len(head))

    def at_end(self) -> bool:
        return self.at == len(self.buf) and self._section.at_end()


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


#: ``_add`` works on this many bytes at a time: big integers that still fit the CPU's cache.
_ADD_CHUNK = 64 * 1024
_LOW_BITS = int.from_bytes(b"\x7f" * _ADD_CHUNK, "little")
_TOP_BITS = int.from_bytes(b"\x80" * _ADD_CHUNK, "little")


def _add(left: bytes, right: bytes) -> bytes:
    """Add two equally long byte strings byte by byte (mod 256), without carries."""
    if not right:
        return left
    first = right[0]
    if right.count(first) == len(right):
        return _add_constant(left, first)
    # One big int holds the bytes little-endian; the low 7 bits of each byte add
    # without carrying into the next one, and the two top bits combine with XOR.
    out = []
    for at in range(0, len(left), _ADD_CHUNK):
        piece = left[at : at + _ADD_CHUNK]
        x = int.from_bytes(piece, "little")
        y = int.from_bytes(right[at : at + _ADD_CHUNK], "little")
        total = ((x & _LOW_BITS) + (y & _LOW_BITS)) ^ ((x ^ y) & _TOP_BITS)
        out.append(total.to_bytes(len(piece), "little"))
    return b"".join(out)


def _long_number(buf: bytes, at: int, value: int) -> tuple[int, int]:
    """The rest of a number whose first two bytes are read: ``(value, next position)``."""
    for _ in range(_MAX_NUMBER - 2):
        code = buf[at]
        at += 1
        value = value << 7 | code & 0x7F
        if not code & 0x80:
            if value >= 1 << 63:
                break
            return value, at
    raise HPatchError("a number in the patch is too large")


#: A run of one value at least this long is added by itself, not with the runs around it.
_LONG_RUN = 1024
#: Ready-made runs of add bytes, by value and length: most runs are a few bytes long.
_SHORT_RUN = 64
_ZEROS = [bytes(n) for n in range(_SHORT_RUN)]
_ONES = [b"\xff" * n for n in range(_SHORT_RUN)]


class _Rle:
    """``HDIFF13``'s add stream: a control stream of runs and a stream of bytes."""

    def __init__(self, ctrl: _Buffered, code: _Buffered) -> None:
        self._ctrl, self._code = ctrl, code
        self._left = 0  # what is left of the current run
        self._kind = 0  # 0: add 0, 1: add 255, 2: add ``_value``, 3: add the next code bytes
        self._value = 0

    def add(self, data: bytes) -> bytes:
        """Consume the add bytes for ``data`` and return ``data`` plus them."""
        ctrl, code = self._ctrl, self._code
        run, kind, value = self._left, self._kind, self._value
        size = len(data)
        done: list[bytes] = []  # finished output up to ``start``
        adds: list[bytes] = []  # the add bytes from ``start`` to ``at``
        start = at = 0
        buf, pos, safe = ctrl.buf, ctrl.at, 0
        while at < size:
            if not run:
                if pos >= safe:
                    ctrl.at = pos
                    whole = ctrl.fill(_MAX_NUMBER)
                    buf, pos = ctrl.buf, ctrl.at
                    safe = len(buf) - _MAX_NUMBER + 1 if whole else pos + 1
                try:
                    first = buf[pos]
                    pos += 1
                    run = first & 0x1F
                    if first & 0x20:
                        byte = buf[pos]
                        pos += 1
                        run = run << 7 | byte & 0x7F
                        if byte & 0x80:
                            run, pos = _long_number(buf, pos, run)
                except IndexError:
                    raise HPatchError("the patch's add stream runs out") from None
                run += 1
                kind = first >> 6
                if kind == 2:
                    value = code.read(1)[0]
            take = run if run <= size - at else size - at
            if kind == 3:
                adds.append(code.read(take))
            elif take >= _LONG_RUN:
                if adds:
                    done.append(_add(data[start:at], b"".join(adds)))
                    adds = []
                start = at + take
                done.append(_add_constant(data[at:start], (0, 255, value)[kind]))
            elif kind == 2:
                adds.append(bytes((value,)) * take)
            elif take < _SHORT_RUN:
                adds.append(_ONES[take] if kind else _ZEROS[take])
            else:
                adds.append((b"\xff" if kind else b"\0") * take)
            run -= take
            at += take
        ctrl.at = pos
        self._left, self._kind, self._value = run, kind, value
        if adds:
            done.append(_add(data[start:], b"".join(adds)))
        return done[0] if len(done) == 1 else b"".join(done)

    def finished(self) -> bool:
        return not self._left and self._ctrl.at_end() and self._code.at_end()


class _Rle0:
    """``HDIFFSF20``'s add stream: a length with nothing added, then a length with bytes."""

    def __init__(self, step: bytes, at: int) -> None:
        self._step, self._at = step, at
        self._left = 0
        self._add = True  # the first length, read before anything else, adds nothing

    def add(self, data: bytes) -> bytes:
        """Consume the add bytes for ``data`` and return ``data`` plus them."""
        buf, pos, run, adding = self._step, self._at, self._left, self._add
        size = len(data)
        done: list[bytes] = []  # finished output up to ``start``
        adds: list[bytes] = []  # the add bytes from ``start`` to ``at``
        start = at = 0
        while at < size:
            if not run:
                adding = not adding
                try:
                    run = buf[pos]
                    pos += 1
                    if run & 0x80:
                        byte = buf[pos]
                        pos += 1
                        run = (run & 0x7F) << 7 | byte & 0x7F
                        if byte & 0x80:
                            run, pos = _long_number(buf, pos, run)
                except IndexError:
                    raise HPatchError("the patch's add stream runs out") from None
                if not run:
                    continue
            take = run if run <= size - at else size - at
            if adding:
                piece = buf[pos : pos + take]
                if len(piece) != take:
                    raise HPatchError("the patch's add stream runs out")
                pos += take
                adds.append(piece)
            elif take < _SHORT_RUN:
                adds.append(_ZEROS[take])
            elif take < _LONG_RUN:
                adds.append(bytes(take))
            else:
                if adds:
                    done.append(_add(data[start:at], b"".join(adds)))
                    adds = []
                start = at + take
                done.append(data[at:start])
            run -= take
            at += take
        self._at, self._left, self._add = pos, run, adding
        if adds:
            done.append(_add(data[start:], b"".join(adds)))
        return done[0] if len(done) == 1 else b"".join(done)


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


class _Window:
    """The next ``BLOCK`` bytes of the new file, before the add stream is added to them.

    Covers can be a few bytes long, so they are collected here and added to in one go.
    """

    def __init__(self, out: _Output, old: BinaryIO | None, fresh: _Buffered) -> None:
        self._out, self._old, self._fresh = out, old, fresh
        self._parts: list[bytes] = []
        self._size = 0
        self._gaps: list[tuple[int, int]] = []  # (start, end) of bytes from the patch itself
        #: Adds the add stream to ``data``, given the gaps in it.
        self.add: Callable[[bytes, list[tuple[int, int]]], bytes] = lambda data, _gaps: data

    def copy_new(self, size: int) -> None:
        """Take ``size`` new bytes from the patch; nothing is added to them."""
        while size:
            at = self._size
            take = size if size <= BLOCK - at else BLOCK - at
            self._parts.append(self._fresh.read(take))
            self._gaps.append((at, at + take))
            self._size = at + take
            size -= take
            if self._size == BLOCK:
                self.flush()

    def copy_old(self, pos: int, size: int) -> None:
        """Take ``size`` bytes of the old file from ``pos``."""
        old = self._old
        assert old is not None
        while size:
            take = size if size <= BLOCK - self._size else BLOCK - self._size
            old.seek(pos)
            piece = old.read(take)
            if len(piece) != take:
                raise HPatchError("the old file is shorter than the patch expects")
            self._parts.append(piece)
            self._size += take
            pos += take
            size -= take
            if self._size == BLOCK:
                self.flush()

    def flush(self) -> None:
        self._out.check_cancel()
        if self._size:
            parts, gaps = self._parts, self._gaps
            self._parts, self._gaps, self._size = [], [], 0
            self._out.write(self.add(parts[0] if len(parts) == 1 else b"".join(parts), gaps))


def _read_covers(buf: bytes, at: int, stop: int, limit: int) -> tuple[list[int], int]:
    """Read up to ``limit`` covers that start before ``stop``.

    Returns them as one flat list (old position relative to the end of the last cover, gap,
    length, and so on) and the position after them.
    """
    numbers: list[int] = []
    put = numbers.append
    try:
        while limit and at < stop:
            limit -= 1
            first = buf[at]
            at += 1
            value = first & 0x3F
            if first & 0x40:
                code = buf[at]
                at += 1
                value = value << 7 | code & 0x7F
                if code & 0x80:
                    value, at = _long_number(buf, at, value)
            put(-value if first & 0x80 else value)
            value = buf[at]
            at += 1
            if value & 0x80:
                code = buf[at]
                at += 1
                value = (value & 0x7F) << 7 | code & 0x7F
                if code & 0x80:
                    value, at = _long_number(buf, at, value)
            put(value)
            value = buf[at]
            at += 1
            if value & 0x80:
                code = buf[at]
                at += 1
                value = (value & 0x7F) << 7 | code & 0x7F
                if code & 0x80:
                    value, at = _long_number(buf, at, value)
            put(value)
    except IndexError:
        raise HPatchError("the patch's cover list runs out") from None
    return numbers, at


def _apply_13(
    head: _Head, sections: list[_Section], old: BinaryIO | None, out: _Output
) -> None:
    covers, ctrl, code, data = (_Buffered(section) for section in sections)
    rle = _Rle(ctrl, code)
    window = _Window(out, old, data)

    def add(block: bytes, gaps: list[tuple[int, int]]) -> bytes:
        # The add stream runs over the gaps too, but its bytes there are not used.
        added = rle.add(block)
        if not gaps or added is block:
            return added
        fixed = bytearray(added)
        for start, end in gaps:
            fixed[start:end] = block[start:end]
        return bytes(fixed)

    window.add = add
    old_end = 0
    room = head.new_size
    remaining = head.cover_count
    whole = 3 * _MAX_NUMBER  # no cover is longer than this
    while remaining:
        out.check_cancel()
        if covers.fill(whole):
            stop = len(covers.buf) - whole + 1
        else:
            stop = len(covers.buf)
        numbers, covers.at = _read_covers(
            covers.buf, covers.at, stop, min(remaining, _COVER_BATCH)
        )
        if not numbers:
            raise HPatchError("the patch's cover list runs out")
        remaining -= len(numbers) // 3
        each = iter(numbers)
        for delta, gap, length in zip(each, each, each, strict=True):
            old_pos = old_end + delta
            room -= gap + length
            if room < 0:
                raise HPatchError("the patch writes past its new file")
            if gap:
                window.copy_new(gap)
            old_end = old_pos + length
            if length:
                if old_pos < 0 or old_end > head.old_size:
                    raise HPatchError("the patch reads past its old file")
                window.copy_old(old_pos, length)
    window.copy_new(room)
    window.flush()
    if out.written != head.new_size:
        raise HPatchError("the patch did not produce its new file")
    if not (covers.at_end() and data.at_end() and rle.finished()):
        raise HPatchError("the patch's streams do not end where its header says")


def _add_around_gaps(rle: _Rle0, block: bytes, gaps: list[tuple[int, int]]) -> bytes:
    """Add ``rle``, which knows nothing of the gaps, to the old bytes between them."""
    if not gaps:
        return rle.add(block)
    pieces = []
    at = 0
    for start, end in gaps:
        pieces.append(block[at:start])
        at = end
    pieces.append(block[at:])
    added = rle.add(b"".join(pieces))
    out = []
    at = 0
    for piece, (start, end) in zip(pieces, gaps, strict=False):
        out.append(added[at : at + len(piece)])
        out.append(block[start:end])
        at += len(piece)
    out.append(added[at:])
    return b"".join(out)


def _apply_sf(head: _Head, section: _Section, old: BinaryIO | None, out: _Output) -> None:
    stream = _Buffered(section)
    window = _Window(out, old, stream)
    remaining = head.cover_count
    old_end = 0
    room = head.new_size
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
        covers = step[:cover_size]
        window.add = functools.partial(_add_around_gaps, _Rle0(step, cover_size))
        at = 0
        while at < cover_size:
            out.check_cancel()
            if remaining <= 0:
                raise HPatchError("the patch has more covers than it declares")
            numbers, at = _read_covers(
                covers, at, cover_size, min(remaining, _COVER_BATCH)
            )
            each = iter(numbers)
            for delta, gap, length in zip(each, each, each, strict=True):
                old_pos = old_end + delta
                room -= gap + length
                if room < 0:
                    raise HPatchError("the patch writes past its new file")
                if gap:
                    window.copy_new(gap)
                old_end = old_pos + length
                if length:
                    if old_pos < 0 or old_end > head.old_size:
                        raise HPatchError("the patch reads past its old file")
                    window.copy_old(old_pos, length)
                elif remaining != 1:
                    raise HPatchError("an empty cover before the last one")
                remaining -= 1
        window.flush()  # the next step has its own add stream
    if room or out.written != head.new_size:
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
