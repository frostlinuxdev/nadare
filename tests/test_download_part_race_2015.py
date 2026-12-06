# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P01 F7 (#2015): a link planted at a ``.part`` path after the check is not followed.

``_drop_symlinked_part`` removes a link it finds, but the open came after it: a link planted in
between sent the download through the link onto its target. The open itself now refuses a link
(``O_NOFOLLOW``), so the race ends in an error and the target stays as it was.
"""

from __future__ import annotations

import pytest
from _httpserver import Server

from nadare.core import download

BODY = b"game data " * 100


@pytest.fixture
def victim(tmp_path):
    path = tmp_path / "victim.txt"
    path.write_text("precious")
    return path


@pytest.fixture
def racing(monkeypatch, victim):
    """Drop a planted link as before, then plant one again before the open."""
    real = download._drop_symlinked_part

    def drop_then_plant(part):
        real(part)
        part.symlink_to(victim)

    monkeypatch.setattr(download, "_drop_symlinked_part", drop_then_plant)


def test_a_link_planted_after_the_check_is_not_written_through(tmp_path, victim, racing):
    server = Server({"/file.bin": BODY})
    try:
        with pytest.raises((download.DownloadError, OSError)):
            download.download(server.url + "/file.bin", tmp_path / "file.bin", retries=1)
    finally:
        server.close()
    assert victim.read_text() == "precious"


@pytest.mark.parametrize("mode", ["wb", "ab", "r+b", "rb"])
def test_open_part_refuses_a_link(tmp_path, victim, mode):
    part = tmp_path / "x.part"
    part.symlink_to(victim)
    with pytest.raises(OSError):
        download._open_part(part, mode)
    assert victim.read_text() == "precious"


def test_open_part_modes_behave_like_open(tmp_path):
    part = tmp_path / "x.part"
    with download._open_part(part, "wb") as fh:
        fh.write(b"abc")
    with download._open_part(part, "ab") as fh:
        fh.write(b"def")
    with download._open_part(part, "r+b") as fh:
        fh.seek(1)
        fh.write(b"X")
    with download._open_part(part, "rb") as fh:
        assert fh.read() == b"aXcdef"
    with download._open_part(part, "wb") as fh:
        fh.write(b"z")
    assert part.read_bytes() == b"z"
