# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A zstd frame that states its own size cannot unpack past the size Nadare allows."""

from __future__ import annotations

import hashlib
import tracemalloc

import pytest
import zstandard

from nadare.core import railrepo

MIB = 1 << 20


def _peak(action) -> int:
    tracemalloc.start()
    try:
        action()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _refused(data: bytes, limit: int):
    def run() -> None:
        with pytest.raises(railrepo.RailError):
            railrepo._zstd_decompress(data, limit, "manifest")

    return run


def test_a_frame_stating_more_than_the_limit_is_refused_without_unpacking() -> None:
    bomb = zstandard.ZstdCompressor().compress(bytes(32 * MIB))
    assert zstandard.frame_content_size(bomb) == 32 * MIB
    assert _peak(_refused(bomb, 1000)) < 4 * MIB


def test_a_frame_without_a_size_is_held_to_the_limit() -> None:
    bomb = zstandard.ZstdCompressor(write_content_size=False).compress(bytes(32 * MIB))
    assert zstandard.frame_content_size(bomb) == -1
    assert _peak(_refused(bomb, 1000)) < 4 * MIB


@pytest.mark.parametrize(
    ("plain", "stated"),
    [(b"", True), (b"x", True), (b"x", False), (b"rail" * 5000, True), (b"rail" * 5000, False)],
)
def test_a_frame_of_the_expected_size_unpacks(plain: bytes, stated: bool) -> None:
    data = zstandard.ZstdCompressor(write_content_size=stated).compress(plain)
    assert railrepo._zstd_decompress(data, len(plain), "manifest") == plain


def test_a_chunk_stating_more_than_its_size_is_refused_without_unpacking() -> None:
    data = zstandard.ZstdCompressor().compress(bytes(32 * MIB))
    chunk = railrepo.Chunk(
        size=1000,
        compressed_size=len(data),
        compressed_md5=hashlib.md5(data).digest(),
        md5=hashlib.md5(bytes(1000)).digest(),
        method=3,
    )

    def run() -> None:
        with pytest.raises(railrepo.RailError):
            railrepo.decode_chunk(data, chunk)

    assert _peak(run) < 4 * MIB
