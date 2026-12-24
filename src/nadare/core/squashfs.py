# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Read one small file out of a SquashFS image (or an AppImage) without running anything.

osu!'s version lives in ``usr/bin/sq.version`` inside its AppImage. Asking the AppImage
(``--appimage-extract``) runs the file's own code, before the player pressed Play and outside
the game's sandbox (#2322 security 8). This reader parses the SquashFS 4.0 payload instead.

Only what one lookup needs is implemented: the superblock, metadata blocks, directory listings,
regular-file inodes, data blocks and fragments. gzip, xz and zstd are read; other compressors
raise :class:`SquashfsError`. Every size and count is capped, so a damaged or hostile file ends
in :class:`SquashfsError`, never a hang or a large allocation.
"""

from __future__ import annotations

import lzma
import os
import stat
import struct
import zlib
from pathlib import Path
from typing import BinaryIO

_MAGIC = b"hsqs"
_SUPERBLOCK = struct.Struct("<4sIIIIHHHHHHQQQQQQQQ")
_META_MAX = 8192
_META_CAP = 4 * 1024 * 1024  # bytes of metadata read for one lookup
_BLOCK_UNCOMPRESSED = 1 << 24
_DATA_UNCOMPRESSED = 1 << 24
_NO_FRAGMENT = 0xFFFFFFFF
_MAX_DEPTH = 32
_MAX_BLOCK = 1 << 20

_GZIP, _XZ, _ZSTD = 1, 4, 6
_DIR, _FILE, _LDIR, _LFILE = 1, 2, 8, 9


class SquashfsError(Exception):
    """The image cannot be read (not SquashFS, damaged, or an unsupported compressor)."""


class NotFound(SquashfsError):
    """The path is not a regular file in the image."""


def appimage_offset(path: Path | str) -> int:
    """Where a type-2 AppImage's SquashFS starts: right after the ELF runtime's section headers."""
    with _open(path) as handle:
        return _elf_end(handle)


def read_member(
    path: Path | str,
    member: str,
    *,
    offset: int | None = None,
    max_bytes: int = 64 * 1024,
) -> bytes:
    """Return ``member``'s bytes (``a/b/c``, no leading slash).

    ``offset`` is where the SquashFS starts; ``None`` finds it after an AppImage's runtime.
    A symbolic link at ``path`` is refused, and so is a member larger than ``max_bytes``.
    """
    parts = [p for p in member.split("/") if p]
    if not parts or len(parts) > _MAX_DEPTH or any(p in (".", "..") for p in parts):
        raise NotFound(member)
    with _open(path) as handle:
        start = _elf_end(handle) if offset is None else offset
        image = _Image(handle, start)
        return image.read(parts, max_bytes)


def _open(path: Path | str) -> BinaryIO:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        raise SquashfsError(f"cannot open {path}: {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SquashfsError(f"{path} is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _elf_end(handle: BinaryIO) -> int:
    handle.seek(0)
    head = handle.read(64)
    if len(head) < 52 or head[:4] != b"\x7fELF":
        raise SquashfsError("not an ELF file")
    order = {1: "<", 2: ">"}.get(head[5])
    if order is None:
        raise SquashfsError("unknown ELF byte order")
    if head[4] == 2 and len(head) >= 64:
        shoff = struct.unpack_from(order + "Q", head, 0x28)[0]
        entsize, count = struct.unpack_from(order + "HH", head, 0x3A)
    elif head[4] == 1:
        shoff = struct.unpack_from(order + "I", head, 0x20)[0]
        entsize, count = struct.unpack_from(order + "HH", head, 0x2E)
    else:
        raise SquashfsError("unknown ELF class")
    return shoff + entsize * count


class _Image:
    def __init__(self, handle: BinaryIO, start: int) -> None:
        self.handle = handle
        self.start = start
        # Offsets come from the file itself: one past its end is refused before any seek.
        self.file_size = handle.seek(0, os.SEEK_END)
        if not 0 <= start <= self.file_size:
            raise SquashfsError("no SquashFS image in the file")
        handle.seek(start)
        raw = handle.read(_SUPERBLOCK.size)
        if len(raw) < _SUPERBLOCK.size:
            raise SquashfsError("no SquashFS superblock")
        (
            magic,
            _inodes,
            _mtime,
            self.block_size,
            self.fragments,
            self.compressor,
            _block_log,
            _flags,
            _ids,
            major,
            _minor,
            self.root,
            self.size,
            _id_table,
            _xattr_table,
            self.inode_table,
            self.dir_table,
            self.fragment_table,
            _export_table,
        ) = _SUPERBLOCK.unpack(raw)
        if magic != _MAGIC or major != 4:
            raise SquashfsError("not a SquashFS 4.0 image")
        if self.compressor not in (_GZIP, _XZ, _ZSTD):
            raise SquashfsError(f"unsupported SquashFS compressor {self.compressor}")
        if not 4096 <= self.block_size <= _MAX_BLOCK:
            raise SquashfsError("unreasonable block size")
        self.meta_read = 0

    # ---- low level ------------------------------------------------------------------------
    def _raw(self, position: int, length: int) -> bytes:
        if position < 0 or length < 0 or position + length > self.size:
            raise SquashfsError("read outside the image")
        if self.start + position + length > self.file_size:
            raise SquashfsError("image is cut short")
        self.handle.seek(self.start + position)
        data = self.handle.read(length)
        if len(data) != length:
            raise SquashfsError("image is cut short")
        return data

    def _inflate(self, data: bytes, limit: int) -> bytes:
        try:
            if self.compressor == _GZIP:
                inflater = zlib.decompressobj()
                out = inflater.decompress(data, limit)
                if inflater.unconsumed_tail:
                    raise SquashfsError("block larger than expected")
                return out
            if self.compressor == _XZ:
                out = lzma.LZMADecompressor(lzma.FORMAT_XZ).decompress(data, limit)
                return out
            import zstandard

            # Read as a stream: ``decompress()`` trusts the size the frame names, not a limit.
            with zstandard.ZstdDecompressor().stream_reader(data) as reader:
                out = reader.read(limit + 1)
            if len(out) > limit:
                raise SquashfsError("block larger than expected")
            return out
        except SquashfsError:
            raise
        except Exception as exc:  # noqa: BLE001 - every codec raises its own types
            raise SquashfsError(f"cannot decompress: {exc}") from exc

    def _meta_block(self, position: int) -> tuple[bytes, int]:
        """The metadata block at ``position``: ``(its bytes, where the next block starts)``."""
        (header,) = struct.unpack("<H", self._raw(position, 2))
        length = header & 0x7FFF
        if not 0 < length <= _META_MAX:
            raise SquashfsError("bad metadata block")
        self.meta_read += length
        if self.meta_read > _META_CAP:
            raise SquashfsError("too much metadata for one lookup")
        data = self._raw(position + 2, length)
        if not header & 0x8000:
            data = self._inflate(data, _META_MAX)
        return data, position + 2 + length

    def _meta(self, table: int, block: int, offset: int, length: int) -> bytes:
        """``length`` bytes of the metadata stream at ``table + block``, from ``offset``."""
        position = table + block
        out = b""
        while len(out) < offset + length:
            data, position = self._meta_block(position)
            out += data
        return out[offset : offset + length]

    # ---- lookup ---------------------------------------------------------------------------
    def read(self, parts: list[str], max_bytes: int) -> bytes:
        ref = self.root
        for depth, name in enumerate(parts):
            kind, fields = self._inode(ref)
            if kind not in (_DIR, _LDIR):
                raise NotFound("/".join(parts[: depth + 1]))
            found = self._find(fields, name.encode("utf-8", "surrogateescape"))
            if found is None:
                raise NotFound("/".join(parts[: depth + 1]))
            ref = found
        kind, fields = self._inode(ref)
        if kind not in (_FILE, _LFILE):
            raise NotFound("/".join(parts))
        return self._file(fields, max_bytes)

    def _inode(self, ref: int) -> tuple[int, dict[str, int]]:
        block, offset = ref >> 16, ref & 0xFFFF
        if offset >= _META_MAX:
            raise SquashfsError("bad inode reference")
        (kind,) = struct.unpack("<H", self._meta(self.inode_table, block, offset, 2))
        body = offset + 16
        if kind == _DIR:
            start, _links, size, at, _parent = struct.unpack(
                "<IIHHI", self._meta(self.inode_table, block, body, 16)
            )
            return kind, {"start": start, "size": size, "at": at}
        if kind == _LDIR:
            _links, size, start, _parent, _count, at, _xattr = struct.unpack(
                "<IIIIHHI", self._meta(self.inode_table, block, body, 24)
            )
            return kind, {"start": start, "size": size, "at": at}
        if kind == _FILE:
            start, fragment, frag_at, size = struct.unpack(
                "<IIII", self._meta(self.inode_table, block, body, 16)
            )
            head = 16
        elif kind == _LFILE:
            start, size, _sparse, _links, fragment, frag_at, _xattr = struct.unpack(
                "<QQQIIII", self._meta(self.inode_table, block, body, 40)
            )
            head = 40
        else:
            return kind, {}
        return kind, {
            "start": start,
            "size": size,
            "fragment": fragment,
            "frag_at": frag_at,
            "sizes_at": body + head,
            "block": block,
        }

    def _find(self, directory: dict[str, int], name: bytes) -> int | None:
        length = directory["size"] - 3  # the stored size counts "." and ".." as 3 bytes
        if length <= 0:
            return None
        if length > _META_CAP:
            raise SquashfsError("directory listing too large")
        listing = self._meta(self.dir_table, directory["start"], directory["at"], length)
        at = 0
        while at + 12 <= len(listing):
            count, start, _base = struct.unpack_from("<IIi", listing, at)
            at += 12
            if count >= 256:
                raise SquashfsError("bad directory header")
            for _ in range(count + 1):
                if at + 8 > len(listing):
                    raise SquashfsError("directory listing cut short")
                offset, _delta, _kind, name_size = struct.unpack_from("<HhHH", listing, at)
                entry = listing[at + 8 : at + 9 + name_size]
                at += 9 + name_size
                if entry == name:
                    return (start << 16) | offset
        return None

    def _file(self, inode: dict[str, int], max_bytes: int) -> bytes:
        size = inode["size"]
        if size > max_bytes:
            raise SquashfsError(f"member is {size} bytes, more than {max_bytes}")
        whole, tail = divmod(size, self.block_size)
        has_fragment = inode["fragment"] != _NO_FRAGMENT
        count = whole if has_fragment else whole + (1 if tail else 0)
        sizes = struct.unpack(
            f"<{count}I", self._meta(self.inode_table, inode["block"], inode["sizes_at"], 4 * count)
        )
        out = bytearray()
        position = inode["start"]
        for stored in sizes:
            length = stored & ~_DATA_UNCOMPRESSED
            want = min(self.block_size, size - len(out))
            if length == 0:
                out += bytes(want)  # a sparse block
                continue
            data = self._raw(position, length)
            position += length
            if not stored & _DATA_UNCOMPRESSED:
                data = self._inflate(data, self.block_size)
            out += data[:want]
        if has_fragment and tail:
            out += self._fragment(inode["fragment"], inode["frag_at"], tail)
        if len(out) != size:
            raise SquashfsError("member is cut short")
        return bytes(out)

    def _fragment(self, index: int, offset: int, length: int) -> bytes:
        if index >= self.fragments:
            raise SquashfsError("bad fragment index")
        (pointer,) = struct.unpack("<Q", self._raw(self.fragment_table + 8 * (index // 512), 8))
        start, stored, _unused = struct.unpack(
            "<QII", self._meta(pointer, 0, 16 * (index % 512), 16)
        )
        size = stored & ~_BLOCK_UNCOMPRESSED
        if not 0 < size <= self.block_size:
            raise SquashfsError("bad fragment size")
        data = self._raw(start, size)
        if not stored & _BLOCK_UNCOMPRESSED:
            data = self._inflate(data, self.block_size)
        if offset + length > len(data):
            raise SquashfsError("fragment cut short")
        return data[offset : offset + length]
