# SPDX-License-Identifier: GPL-3.0-or-later
"""osu!'s version is read from its AppImage without running the AppImage (#2322 security 8).

Before, the game page's status ran ``osu.AppImage --appimage-extract`` (on the host under
Flatpak), so a replaced or planted AppImage ran code before the player pressed Play.
``core.squashfs`` reads one small file out of the AppImage's SquashFS payload instead.

The fixtures were made with ``mksquashfs`` (squashfs-tools 4.6): a tree with
``usr/bin/sq.version`` (as osu! ships it), 40 other files in ``usr/bin`` and ``usr/lib/libz.so``.
"""

from pathlib import Path

import pytest
from _squashfs_helpers import FIRST, FIXTURES, NEXT, fake_appimage

from nadare.backends import native
from nadare.core import squashfs

MEMBER = "usr/bin/sq.version"


def _appimage(path: Path, payload: Path) -> Path:
    return fake_appimage(path, payload.stem)


@pytest.mark.parametrize("name", ["gzip", "nofrag", "zstd", "xz"])
def test_reads_the_member_for_each_compressor(name):
    text = squashfs.read_member(FIXTURES / f"{name}.sqfs", MEMBER, offset=0, max_bytes=4096)
    assert f"<version>{FIRST}</version>".encode() in text


def test_reads_other_members_and_misses_cleanly():
    image = FIXTURES / "gzip.sqfs"
    assert squashfs.read_member(image, "usr/bin/a37.dll", offset=0) == b"file 37\n"
    assert squashfs.read_member(image, "usr/lib/libz.so", offset=0) == b"x\n"
    with pytest.raises(squashfs.NotFound):
        squashfs.read_member(image, "usr/bin/nope", offset=0)
    with pytest.raises(squashfs.NotFound):
        squashfs.read_member(image, "usr/bin/a1.dll/deeper", offset=0)
    with pytest.raises(squashfs.NotFound):
        squashfs.read_member(image, "usr", offset=0)  # a folder is not a file


def test_an_unsupported_compressor_is_an_error_not_a_guess():
    with pytest.raises(squashfs.SquashfsError):
        squashfs.read_member(FIXTURES / "lz4.sqfs", MEMBER, offset=0)


def test_a_member_larger_than_the_cap_is_refused():
    with pytest.raises(squashfs.SquashfsError):
        squashfs.read_member(FIXTURES / "gzip.sqfs", MEMBER, offset=0, max_bytes=16)


def test_the_payload_is_found_after_the_elf_runtime(tmp_path):
    image = _appimage(tmp_path / "osu.AppImage", FIXTURES / "gzip.sqfs")
    assert squashfs.appimage_offset(image) == 64 + 128
    assert FIRST.encode() in squashfs.read_member(image, MEMBER)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"#!/bin/sh\necho hi\n",
        b"\x7fELF" + b"\0" * 60,  # no SquashFS after the header
    ],
)
def test_not_an_appimage_is_an_error(tmp_path, data):
    path = tmp_path / "osu.AppImage"
    path.write_bytes(data)
    with pytest.raises(squashfs.SquashfsError):
        squashfs.read_member(path, MEMBER)


def test_damaged_payloads_never_raise_anything_else(tmp_path):
    """Flip bytes all over the image: only SquashfsError (or a result) comes out, never a hang."""
    good = (FIXTURES / "gzip.sqfs").read_bytes()
    for at in range(0, len(good), 7):
        bad = bytearray(good)
        bad[at] ^= 0xFF
        path = tmp_path / "bad.sqfs"
        path.write_bytes(bytes(bad))
        try:
            squashfs.read_member(path, MEMBER, offset=0, max_bytes=4096)
        except squashfs.SquashfsError:
            pass


# ---- osu!: no process is started -----------------------------------------------------------


@pytest.fixture
def no_processes(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("reading the version must not start a process")

    monkeypatch.setattr(native.subprocess, "run", refuse)
    monkeypatch.setattr(native.subprocess, "Popen", refuse)


def test_osu_version_comes_from_the_payload_without_running_it(tmp_path, no_processes):
    image = _appimage(tmp_path / "install" / "osu.AppImage", FIXTURES / "gzip.sqfs")
    assert native._read_appimage_version(image) == FIRST
    assert sorted(p.name for p in image.parent.iterdir()) == ["osu.AppImage"]  # no scratch left


def test_osu_version_is_none_for_an_unreadable_appimage(tmp_path, no_processes):
    path = tmp_path / "osu.AppImage"
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    assert native._read_appimage_version(path) is None
    lz4 = _appimage(tmp_path / "lz4.AppImage", FIXTURES / "lz4.sqfs")
    assert native._read_appimage_version(lz4) is None


def test_a_link_is_not_followed(tmp_path, no_processes):
    real = _appimage(tmp_path / "elsewhere" / "osu.AppImage", FIXTURES / "gzip.sqfs")
    link = tmp_path / "install" / "osu.AppImage"
    link.parent.mkdir()
    link.symlink_to(real)
    assert native._read_appimage_version(link) is None


def test_the_next_version_is_read_after_osu_replaced_its_file(tmp_path, no_processes):
    image = _appimage(tmp_path / "osu.AppImage", FIXTURES / "gzip.sqfs")
    assert native._read_appimage_version(image) == FIRST
    _appimage(image, FIXTURES / "gzip-next.sqfs")
    assert native._read_appimage_version(image) == NEXT


def test_osu_version_is_none_when_reading_fails_midway(tmp_path, monkeypatch, no_processes):
    """A disk error after the file opened is no version, not a failed status (#2322)."""
    image = fake_appimage(tmp_path / "osu.AppImage")

    def broken(*a, **k):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(squashfs._Image, "read", broken)
    assert native._read_appimage_version(image) is None


def test_a_zstd_block_cannot_grow_past_its_cap():
    zstandard = pytest.importorskip("zstandard")
    image = squashfs._Image.__new__(squashfs._Image)
    image.compressor = squashfs._ZSTD
    packed = zstandard.ZstdCompressor().compress(bytes(8192))
    assert image._inflate(packed, 8192) == bytes(8192)
    # The frame names its own size, and that must not win over the cap.
    with pytest.raises(squashfs.SquashfsError):
        image._inflate(zstandard.ZstdCompressor().compress(bytes(8193)), 8192)


@pytest.mark.parametrize("sections_at", [2**64 - 1, 2**63 - 1, 2**40])
def test_a_payload_offset_outside_the_file_is_an_error(tmp_path, sections_at):
    head = bytearray(264)
    head[:6] = b"\x7fELF\x02\x01"
    head[0x28:0x30] = sections_at.to_bytes(8, "little")
    path = tmp_path / "osu.AppImage"
    path.write_bytes(head)
    with pytest.raises(squashfs.SquashfsError):
        squashfs.read_member(path, "usr/bin/sq.version")
    assert native._read_appimage_version(path) is None


def test_an_image_that_claims_to_be_huge_is_an_error(tmp_path):
    path = fake_appimage(tmp_path / "osu.AppImage")
    data = bytearray(path.read_bytes())
    start = squashfs.appimage_offset(path)
    data[start + 32 : start + 48] = ((2**63 - 1) & ~0xFFFF).to_bytes(8, "little") + (
        2**64 - 1
    ).to_bytes(8, "little")
    data[start + 64 : start + 72] = (2**63 - 1).to_bytes(8, "little")
    path.write_bytes(data)
    with pytest.raises(squashfs.SquashfsError):
        squashfs.read_member(path, "usr/bin/sq.version")
