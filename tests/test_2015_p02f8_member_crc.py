# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2015 P02 F8: a streamed zip install does not read every installed file a second time.

The done record keeps each member's CRC-32, so a later sync can tell an untouched file from a
changed one. A streamed zip member is checked against the archive's own CRC-32 while it is
written (and an already-current member is checked against it before it is skipped), so that
value is the file's CRC-32. The record now takes it from the archive instead of reading the
whole install back. A file a later pack keeps takes the CRC-32 that pack recorded.
"""

from __future__ import annotations

import zlib
from pathlib import Path

import pytest
from test_directdl_stream_hash import content, done_record, make_zip, server, zip_plan

from nadare.core import directdl as dd

__all__ = ["server"]  # the fixture, imported for pytest


def _crc(data: bytes) -> str:
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08X}"


def _count_reads(monkeypatch) -> list[Path]:
    reads: list[Path] = []
    real = dd._crc32_file

    def counting(path: Path, cancel=None) -> str:
        reads.append(Path(path))
        return real(path, cancel)

    monkeypatch.setattr(dd, "_crc32_file", counting)
    return reads


def test_a_fresh_streamed_install_records_the_crcs_without_reading_files_back(
    server, tmp_path, monkeypatch
):
    blob = make_zip(content())
    s = server({"/g.zip": blob})
    reads = _count_reads(monkeypatch)
    assert dd.sync(zip_plan(s.url + "/g.zip", blob), tmp_path) == {"downloaded": 1, "skipped": 0}
    assert s.ranges  # it really streamed
    assert reads == []
    record = done_record(tmp_path)
    assert record["member_crc32"] == {name: _crc(data) for name, data in content().items()}


def test_members_already_current_are_recorded_with_the_archive_crc(server, tmp_path, monkeypatch):
    blob = make_zip(content())
    s = server({"/g.zip": blob})
    for name, data in content().items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    reads = _count_reads(monkeypatch)
    dd.sync(zip_plan(s.url + "/g.zip", blob), tmp_path)
    # Each current member is read once, to check it before it is skipped; never twice.
    assert sorted(p.relative_to(tmp_path).as_posix() for p in reads) == sorted(content())
    assert done_record(tmp_path)["member_crc32"] == {
        name: _crc(data) for name, data in content().items()
    }


def test_the_recorded_crcs_still_catch_a_file_changed_after_the_install(server, tmp_path):
    blob = make_zip(content())
    s = server({"/g.zip": blob})
    plan = zip_plan(s.url + "/g.zip", blob)
    dd.sync(plan, tmp_path)
    (tmp_path / "readme.txt").write_bytes(b"HELLO\n")  # same size, other bytes
    assert dd.sync(plan, tmp_path)["downloaded"] == 1
    assert (tmp_path / "readme.txt").read_bytes() == b"hello\n"


def test_a_known_crc_is_used_and_an_unknown_one_is_read(tmp_path, monkeypatch):
    (tmp_path / "a").write_bytes(b"aaa")
    (tmp_path / "b").write_bytes(b"bbb")
    reads = _count_reads(monkeypatch)
    plan = dd.Plan("T", "1", archives=())
    archive = dd.Archive("g", dd.RemoteFile("g.zip", "https://example.invalid/g.zip", 1))
    dd._write_done(plan, archive, tmp_path, ["a", "b"], member_crcs={"a": "0badc0de"})
    assert [p.name for p in reads] == ["b"]
    assert done_record(tmp_path)["member_crc32"] == {"a": "0BADC0DE", "b": _crc(b"bbb")}


@pytest.mark.parametrize("bad", [None, 5, "xyz", "123456789"])
def test_a_malformed_known_crc_is_not_trusted(tmp_path, bad):
    (tmp_path / "a").write_bytes(b"aaa")
    plan = dd.Plan("T", "1", archives=())
    archive = dd.Archive("g", dd.RemoteFile("g.zip", "https://example.invalid/g.zip", 1))
    dd._write_done(plan, archive, tmp_path, ["a"], member_crcs={"a": bad})
    assert done_record(tmp_path)["member_crc32"] == {"a": _crc(b"aaa")}
