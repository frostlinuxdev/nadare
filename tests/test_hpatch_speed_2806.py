# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Patches made of very many small covers are applied a window at a time (#2806).

A publisher's patch for a packed file can hold a million covers of a few bytes. Adding to and
writing each one by itself took most of the time of an update. The result, the refusals and the
memory limit stay what they were.
"""

from __future__ import annotations

import errno
import random
import tracemalloc

import pytest
from _hpatch_patches import make_13, make_sf

from nadare.core import hpatch

MAKERS = {"13": make_13, "sf": make_sf}


class _Sink:
    """Collects the new file and counts how it was written."""

    def __init__(self) -> None:
        self.blocks: list[bytes] = []
        self.written = 0

    def check_cancel(self) -> None:
        pass

    def write(self, block: bytes) -> None:
        self.blocks.append(bytes(block))
        self.written += len(block)


def _files(tmp_path, old: bytes, raw: bytes):
    (tmp_path / "old").write_bytes(old)
    (tmp_path / "patch").write_bytes(raw)
    return tmp_path / "old", tmp_path / "patch"


@pytest.mark.parametrize("kind", sorted(MAKERS))
@pytest.mark.parametrize("window", [1, 7, 64, 5000, 1024 * 1024])
def test_random_patches_give_their_file_at_any_window_size(tmp_path, monkeypatch, kind, window):
    monkeypatch.setattr(hpatch, "BLOCK", window)
    for seed in range(8):
        rng = random.Random(seed)
        old = rng.randbytes(3000)
        raw, new = MAKERS[kind](rng, old, rng.choice([1, 6, 80]), rng.choice([4, 200, 3000]))
        old_path, patch = _files(tmp_path, old, raw)
        hpatch.apply(old_path, patch, tmp_path / "out")
        assert (tmp_path / "out").read_bytes() == new, seed


@pytest.mark.parametrize("kind", sorted(MAKERS))
@pytest.mark.parametrize("ahead", [1, 2, 13])
def test_numbers_may_lie_across_two_reads_of_a_stream(tmp_path, monkeypatch, kind, ahead):
    monkeypatch.setattr(hpatch, "_READ_AHEAD", ahead)
    monkeypatch.setattr(hpatch, "_COVER_BATCH", 3)
    monkeypatch.setattr(hpatch, "_LONG_RUN", 65)
    for seed in range(8):
        rng = random.Random(100 + seed)
        old = rng.randbytes(40000)
        raw, new = MAKERS[kind](rng, old, 40, 1500)
        old_path, patch = _files(tmp_path, old, raw)
        hpatch.apply(old_path, patch, tmp_path / "out")
        assert (tmp_path / "out").read_bytes() == new, seed


@pytest.mark.parametrize("kind", sorted(MAKERS))
def test_small_covers_are_added_to_and_written_together(tmp_path, monkeypatch, kind):
    rng = random.Random(1)
    old = rng.randbytes(60000)
    raw, new = MAKERS[kind](rng, old, 4000, 12)
    old_path, patch = _files(tmp_path, old, raw)
    monkeypatch.setattr(hpatch, "BLOCK", 8192)
    # Every step of an HDIFFSF20 patch has its own add stream, so it ends a window.
    steps = 0 if kind == "13" else 4000
    adds = 0
    add = hpatch._add

    def counted(left, right):
        nonlocal adds
        adds += 1
        return add(left, right)

    monkeypatch.setattr(hpatch, "_add", counted)
    sink = _Sink()
    with open(old_path, "rb") as stream:
        hpatch.apply_body(patch, 0, stream, len(old), sink)
    assert b"".join(sink.blocks) == new
    windows = len(new) // 8192 + 1 + steps
    assert len(sink.blocks) <= windows
    assert adds <= 2 * windows


@pytest.mark.parametrize("kind", sorted(MAKERS))
def test_no_block_is_larger_than_the_window(tmp_path, monkeypatch, kind):
    rng = random.Random(2)
    old = rng.randbytes(50000)
    raw, new = MAKERS[kind](rng, old, 30, 50000)
    old_path, patch = _files(tmp_path, old, raw)
    monkeypatch.setattr(hpatch, "BLOCK", 4096)
    sink = _Sink()
    with open(old_path, "rb") as stream:
        hpatch.apply_body(patch, 0, stream, len(old), sink)
    assert b"".join(sink.blocks) == new
    assert max(map(len, sink.blocks)) <= 4096


def test_memory_stays_small_for_a_large_file(tmp_path):
    """One cover over the whole old file, with nothing added."""
    from _hpatch_patches import _varint

    size = 48 * 1024 * 1024
    with open(tmp_path / "old", "wb") as handle:
        handle.truncate(size)
    cover = b"\0\0" + _varint(size)
    ctrl = _varint(size - 1, 2, 0)
    head = b"HDIFF13&\0" + _varint(size) + _varint(size) + _varint(1)
    head += _varint(len(cover)) + b"\0" + _varint(len(ctrl)) + b"\0\0\0\0\0"
    (tmp_path / "patch").write_bytes(head + cover + ctrl)
    tracemalloc.start()
    try:
        hpatch.apply(tmp_path / "old", tmp_path / "patch", tmp_path / "out")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert (tmp_path / "out").stat().st_size == size
    assert peak < 12 * 1024 * 1024


def test_a_zlib_stream_gives_its_last_bytes_in_small_reads(tmp_path, monkeypatch):
    """The last output may still sit in the unpacker when its input has run out."""
    monkeypatch.setattr(hpatch, "_READ_AHEAD", 1)
    (tmp_path / "patch").write_bytes(
        b"HDIFF13&zlib\0"
        + bytes([4, 0, 0, 0, 0, 4, 6, 0, 0, 4, 0])
        + bytes.fromhex("f16360606000")
        + b"abcd"
    )
    hpatch.apply(None, tmp_path / "patch", tmp_path / "out")
    assert (tmp_path / "out").read_bytes() == b"abcd"


@pytest.mark.parametrize("ask", ["read", "at_end"])
def test_a_failing_disk_is_not_called_a_damaged_patch(tmp_path, ask):
    (tmp_path / "patch").write_bytes(b"xxxx")

    class Broken:
        def read(self, _n: int) -> bytes:
            raise OSError(errno.EIO, "I/O error")

    section = hpatch._Section(tmp_path / "patch", 0, 4 if ask == "read" else 0, 0, "")
    section._reader = Broken()
    try:
        with pytest.raises(OSError) as caught:
            section.read(4) if ask == "read" else section.at_end()
        assert caught.value.errno == errno.EIO
    finally:
        section.close()
