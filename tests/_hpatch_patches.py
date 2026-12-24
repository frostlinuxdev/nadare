# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Random ``HDIFF13`` and ``HDIFFSF20`` patches with a known result, for the patcher's tests."""

from __future__ import annotations

import random


def _varint(value: int, tag_bits: int = 0, tag: int = 0) -> bytes:
    groups = [value & 0x7F]
    value >>= 7
    while value:
        groups.append(value & 0x7F)
        value >>= 7
    groups.reverse()
    width = 7 - tag_bits
    if groups[0] >= 1 << width:
        groups.insert(0, 0)
    out = bytearray()
    for i, group in enumerate(groups):
        byte = group | (tag << (8 - tag_bits) if i == 0 else 0)
        if i + 1 < len(groups):
            byte |= 1 << (width if i == 0 else 7)
        out.append(byte)
    return bytes(out)


def _signed(delta: int) -> bytes:
    return _varint(abs(delta), 1, int(delta < 0))


def _cover_list(rng: random.Random, old_size: int, count: int, longest: int):
    """``count`` random (old position, gap, length); only the last may be empty."""
    covers = []
    for index in range(count):
        length = rng.randint(0 if index == count - 1 else 1, longest)
        covers.append((rng.randint(0, old_size - length), rng.choice([0, 0, 1, 40]), length))
    return covers


def _cover_bytes(covers, old_end: int = 0) -> tuple[bytes, int]:
    out = b""
    for pos, gap, length in covers:
        out += _signed(pos - old_end) + _varint(gap) + _varint(length)
        old_end = pos + length
    return out, old_end


def make_13(rng: random.Random, old: bytes, count: int, longest: int) -> tuple[bytes, bytes]:
    """A random ``HDIFF13`` patch and the file it makes."""
    covers = _cover_list(rng, len(old), count, longest)
    tail = rng.choice([0, 3, 90])
    new_size = sum(gap + length for _, gap, length in covers) + tail
    ctrl, code, adds = b"", b"", bytearray()
    while len(adds) < new_size:
        run = min(rng.choice([1, 2, 63, 64, 65, 700]), new_size - len(adds))
        kind = rng.randrange(4)
        ctrl += _varint(run - 1, 2, kind)
        if kind == 3:
            piece = rng.randbytes(run)
            code += piece
        else:
            value = {0: 0, 1: 255}.get(kind, rng.randrange(256))
            code += bytes([value]) if kind == 2 else b""
            piece = bytes([value]) * run
        adds += piece
    fresh, new, at = b"", bytearray(), 0
    for pos, gap, length in [*covers, (0, tail, 0)]:
        piece = rng.randbytes(gap)
        fresh += piece
        new += piece
        at += gap
        new += bytes(
            (a + b) & 255 for a, b in zip(old[pos : pos + length], adds[at:], strict=False)
        )
        at += length
    cover_raw, _ = _cover_bytes(covers)
    sections = (cover_raw, ctrl, code, fresh)
    head = b"HDIFF13&\0" + _varint(new_size) + _varint(len(old)) + _varint(count)
    head += b"".join(_varint(len(s)) + _varint(0) for s in sections)
    return head + b"".join(sections), bytes(new)


def make_sf(rng: random.Random, old: bytes, count: int, longest: int) -> tuple[bytes, bytes]:
    """A random ``HDIFFSF20`` patch and the file it makes."""
    covers = _cover_list(rng, len(old), count, longest)
    body, new, step_mem, old_end = b"", bytearray(), 0, 0
    while covers:
        size = rng.choice([1, 2, 30])
        batch, covers = covers[:size], covers[size:]
        cover_raw, old_end = _cover_bytes(batch, old_end)
        total = sum(length for _, _, length in batch)
        rle, adds, adding = b"", bytearray(), False
        while len(adds) < total:
            run = min(rng.choice([0, 1, 5, 127, 128, 900]), total - len(adds))
            piece = rng.randbytes(run) if adding else bytes(run)
            rle += _varint(run) + (piece if adding else b"")
            adds += piece
            adding = not adding
        fresh, at = b"", 0
        for pos, gap, length in batch:
            piece = rng.randbytes(gap)
            fresh += piece
            new += piece
            pairs = zip(old[pos : pos + length], adds[at:], strict=False)
            new += bytes((a + b) & 255 for a, b in pairs)
            at += length
        step_mem = max(step_mem, len(cover_raw) + len(rle))
        body += _varint(len(cover_raw)) + _varint(len(rle)) + cover_raw + rle + fresh
    head = b"HDIFFSF20&\0" + _varint(len(new)) + _varint(len(old)) + _varint(count)
    return head + _varint(step_mem) + _varint(len(body)) + _varint(0) + body, bytes(new)
