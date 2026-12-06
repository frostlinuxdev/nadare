# SPDX-License-Identifier: GPL-3.0-or-later
"""#2015 (audit 11-30 P03 F6): a krdiff cover list is read in blocks, not whole.

``_covers`` read the compressed section and its decompressed copy into memory at once,
bounded only by ``MAX_COVER_BYTES`` (512 MiB each), so a large or hostile patch cost up to
a gigabyte during an update. The covers are now parsed from a bounded stream, and the
section must still decompress to exactly its declared size.
"""

from __future__ import annotations

import hashlib
import io
import tracemalloc
from pathlib import Path

import pytest
from _krpdiff import build, varint

from nadare.core import krdiff

OLD = [("Client/a.pak", bytes(range(256)) * 1024)]  # 256 KiB of old data


def _many_covers(count: int) -> tuple[bytes, bytes]:
    """A patch whose new file takes one byte from each of ``count`` scattered old places."""
    blob = OLD[0][1]
    ops = []
    out = bytearray()
    for i in range(count):
        pos = (i * 7919) % len(blob)
        ops.append(("old", pos, 1))
        out += blob[pos : pos + 1]
    return build(OLD, [("Client/new.pak", bytes(out))], ops, compress=True), bytes(out)


def _write(tmp_path: Path, patch: bytes) -> Path:
    (tmp_path / "old" / "Client").mkdir(parents=True)
    (tmp_path / "old" / "Client" / "a.pak").write_bytes(OLD[0][1])
    path = tmp_path / "p.krpdiff"
    path.write_bytes(patch)
    return path


def test_the_cover_list_is_not_held_whole(tmp_path):
    patch, new = _many_covers(120_000)
    path = _write(tmp_path, patch)
    header = krdiff.read_header(io.BytesIO(patch))
    assert header.cover_size > 300_000  # the decompressed list the old code held whole
    tracemalloc.start()
    try:
        got = krdiff.apply(path, tmp_path / "old", tmp_path / "out")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert got == {"Client/new.pak": hashlib.md5(new).hexdigest()}
    assert (tmp_path / "out" / "Client" / "new.pak").read_bytes() == new
    assert peak < header.cover_size // 2, (peak, header.cover_size)


def _with_cover_size(patch: bytes, raw: int) -> bytes:
    """``patch`` with its declared decompressed cover size (fourth HDIFF13 field) set to ``raw``."""
    start = patch.index(b"HDIFF13&zstd\0") + len(b"HDIFF13&zstd\0")
    stream = io.BytesIO(patch[start:])
    for _ in range(3):
        krdiff._varint(stream)
    field = start + stream.tell()
    krdiff._varint(stream)
    return patch[:field] + varint(raw) + patch[start + stream.tell() :]


@pytest.mark.parametrize("delta", [-1, 1])
def test_a_cover_section_that_is_not_its_declared_size_is_refused(tmp_path, delta):
    patch, _ = _many_covers(50)
    header = krdiff.read_header(io.BytesIO(patch))
    path = _write(tmp_path, patch)
    path.write_bytes(_with_cover_size(patch, header.cover_size + delta))
    with pytest.raises(krdiff.KrDiffError):
        krdiff.apply(path, tmp_path / "old", tmp_path / "out")
