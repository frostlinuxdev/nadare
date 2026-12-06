# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P03 F5 (#2015): a count in a 7z header never allocates more than the header holds.

A count is a 7z number of up to nine bytes. Before, a few bytes could ask for a list of 2**40
digests, which failed with a bare ``MemoryError`` (or, near a gigabyte, took it), and a short
header could make the file-flag lists ten million entries long. A count must now fit the bytes
left in the header, or the header is refused as a ``SevenZipError``.
"""

from __future__ import annotations

import struct
import tracemalloc

import pytest

from nadare.core import sevenz


def num(value: int) -> bytes:
    """A 7z number: one byte below 0x80, else 0xFF and eight little-endian bytes."""
    return bytes([value]) if value < 0x80 else b"\xff" + struct.pack("<Q", value)


def copy_folder_streams(*, substreams: bytes = b"") -> bytes:
    """StreamsInfo with one stored (copy) folder of 5 bytes, then ``substreams``."""
    unpack = b"\x0b" + num(1) + b"\x00" + num(1) + b"\x01\x00" + b"\x0c" + num(5) + b"\x00"
    return b"\x04" + b"\x07" + unpack + substreams + b"\x00"


def parse(header: bytes):
    return sevenz._parse_header_body(header)


def peak_while(fn) -> int:
    tracemalloc.start()
    try:
        fn()
    except sevenz.SevenZipError:
        pass
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    return peak


def test_a_huge_substream_count_with_digests_is_a_header_error():
    substreams = b"\x08" + b"\x0d" + num(1 << 40) + b"\x0a" + b"\x01" + b"\x00"
    with pytest.raises(sevenz.SevenZipError):
        parse(b"\x01" + copy_folder_streams(substreams=substreams) + b"\x00")


def test_all_defined_digests_need_four_bytes_each():
    substreams = b"\x08" + b"\x0d" + num(1000) + b"\x0a" + b"\x01" + b"\0" * 16 + b"\x00"
    header = b"\x01" + copy_folder_streams(substreams=substreams) + b"\x00"
    assert peak_while(lambda: parse(header)) < 64 << 10
    with pytest.raises(sevenz.SevenZipError, match="too many"):
        parse(header)


def test_a_file_count_beyond_the_header_allocates_nothing_big():
    header = b"\x01" + b"\x05" + num(5_000_000) + b"\x00" + b"\x00"
    assert peak_while(lambda: parse(header)) < 1 << 20
    with pytest.raises(sevenz.SevenZipError, match="too many files"):
        parse(header)


def test_a_long_name_list_is_split_only_as_far_as_the_file_count():
    names = b"\x00" + "a\x00".encode("utf-16-le") + b"\x00\x00" * 1_000_000
    files = b"\x05" + num(1) + b"\x11" + num(len(names)) + names + b"\x00"
    header = b"\x01" + files + b"\x00"
    # The name text itself is about 1 MB; a list of a million empty names would be 8 MB more.
    assert peak_while(lambda: parse(header)) < 4 << 20


def test_a_real_small_archive_still_parses(tmp_path):
    # The same layout as above, sized right: one stored 5-byte file named "a".
    names = b"\x00" + "a\x00".encode("utf-16-le")
    files = b"\x05" + num(1) + b"\x11" + num(len(names)) + names + b"\x00"
    pack = b"\x06" + num(0) + num(1) + b"\x09" + num(5) + b"\x00"
    unpack = b"\x07" + b"\x0b" + num(1) + b"\x00" + num(1) + b"\x01\x00"
    unpack += b"\x0c" + num(5) + b"\x00"
    archive = parse(b"\x01" + b"\x04" + pack + unpack + b"\x00" + files + b"\x00")
    assert [f.path for f in archive.files] == ["a"]
