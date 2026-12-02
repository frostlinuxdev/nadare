# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811 - tests take the fixture imported below as an argument
"""Sophon checks a reused chunk again when it copies it (audit 11-30, #2013).

An update matches old chunks in one scan and copies them later. The copy read the bytes back
without checking them: a file that changed or shrank in between (another writer, a flaky
drive) was installed corrupt and the update recorded as done, with no whole-file check after.
"""

from __future__ import annotations

import pytest

pytest.importorskip("zstandard")

from test_sophon import Build, plan_for, servers  # noqa: E402,F401

from nadare.core import directdl as dd  # noqa: E402
from nadare.core import sophon  # noqa: E402

OLD = b"".join(bytes([i]) * 100 for i in range(1, 5))  # four 100-byte chunks
NEW = OLD[:200] + b"\xaa" * 100 + OLD[300:] + b"\xbb" * 60  # one changed, a tail added


def _change_after_the_scan(monkeypatch, path, change):
    """Run ``change`` once the scan has looked at the old file's last chunk."""
    real = sophon._chunk_matches

    def scanning(fh, chunk):
        result = real(fh, chunk)
        if chunk.offset == 300:
            change(path)
        return result

    monkeypatch.setattr(sophon, "_chunk_matches", scanning)


def test_a_chunk_changed_after_the_scan_is_fetched_not_copied(servers, tmp_path, monkeypatch):
    target = tmp_path / "f.bin"
    target.write_bytes(OLD)
    build = Build({"f.bin": NEW}, chunk_size=100)
    servers(build)

    def scribble(path):
        with open(path, "r+b") as fh:
            fh.write(b"\x00" * 100)  # chunk 0 matched, then changed

    _change_after_the_scan(monkeypatch, target, scribble)
    dd.sync(plan_for(build, "2"), tmp_path, workers=1)
    assert target.read_bytes() == NEW
    assert len(build.chunk_requests()) == 3  # the changed chunk, the tail, and chunk 0 again


def test_a_file_shrunk_after_the_scan_is_not_installed_short(servers, tmp_path, monkeypatch):
    target = tmp_path / "f.bin"
    target.write_bytes(OLD)
    build = Build({"f.bin": NEW}, chunk_size=100)
    servers(build)

    def shrink(path):
        with open(path, "r+b") as fh:
            fh.truncate(150)  # chunk 1 is half there, chunk 3 is gone

    _change_after_the_scan(monkeypatch, target, shrink)
    dd.sync(plan_for(build, "2"), tmp_path, workers=1)
    assert target.read_bytes() == NEW
