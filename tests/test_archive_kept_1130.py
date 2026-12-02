# SPDX-License-Identifier: GPL-3.0-or-later
"""A verified archive is not thrown away because the install folder is in the way (#2011).

Any ``DirectError`` during the unpack that was not caused by an ``OSError`` deleted the cached
archive as corrupt. But the unpack also raises ``DirectError`` when the install folder itself
blocks a member: a folder where a file goes, a file where a folder goes, a symlink in the path.
The archive was hash-checked; the next sync fetched tens of GB again and failed the same way.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import zipfile

import pytest
from _httpserver import Server

from nadare.core import directdl as dd


@pytest.fixture
def server():
    made: list[Server] = []

    def make(objects):
        s = Server(objects)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def _md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _plan(s, archive: bytes) -> dd.Plan:
    source = dd.RemoteFile("g.zip", s.url + "/g.zip", len(archive), md5=_md5(archive))
    return dd.Plan("T", "1", archives=(dd.Archive("g", source, unwrap=("zip",)),))


def _cached(root):
    return [p for p in root.rglob("g.zip") if dd.DL_DIR in p.parts]


def test_a_folder_in_the_way_keeps_the_archive_and_the_retry_does_not_refetch(server, tmp_path):
    archive = _zip({"game.exe": b"MZ" + b"y" * 4096, "data/a.pak": b"a" * 512})
    s = server({"/g.zip": archive})
    plan = _plan(s, archive)
    blocker = tmp_path / "game.exe"
    blocker.mkdir()
    (blocker / "mine.txt").write_text("the player's file")

    with pytest.raises(dd.DirectError, match="in the way"):
        dd.sync(plan, tmp_path)
    kept = _cached(tmp_path)
    assert kept and kept[0].read_bytes() == archive
    assert (blocker / "mine.txt").read_text() == "the player's file"

    requests_before = len(s.ranges)
    shutil.rmtree(blocker)
    assert dd.sync(plan, tmp_path) == {"downloaded": 1, "skipped": 0}
    assert (tmp_path / "game.exe").read_bytes().startswith(b"MZ")
    assert len(s.ranges) == requests_before  # the kept archive was used


def test_a_file_where_a_folder_goes_keeps_the_archive(server, tmp_path):
    archive = _zip({"data/a.pak": b"a" * 512})
    s = server({"/g.zip": archive})
    (tmp_path / "data").write_text("not a folder")

    with pytest.raises(dd.DirectError):
        dd.sync(_plan(s, archive), tmp_path)
    assert _cached(tmp_path)


def test_a_symlink_in_the_install_keeps_the_archive(server, tmp_path):
    archive = _zip({"data/a.pak": b"a" * 512})
    s = server({"/g.zip": archive})
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    elsewhere.mkdir()
    (tmp_path / "data").symlink_to(elsewhere)

    with pytest.raises(dd.DirectError, match="symlink"):
        dd.sync(_plan(s, archive), tmp_path)
    assert _cached(tmp_path)
    assert not any(elsewhere.iterdir())


def test_the_install_path_error_is_a_direct_error():
    """Callers (GUI, CLI, backends) catch DirectError; the new kind must still be one."""
    assert issubclass(dd.InstallPathError, dd.DirectError)
    assert dd._archive_at_fault(dd.DirectError("crc mismatch"))
    wrapped = dd.DirectError("cannot extract g")
    wrapped.__cause__ = dd.InstallPathError("a folder is in the way")
    assert not dd._archive_at_fault(wrapped)
    disk = dd.DirectError("cannot extract g")
    disk.__cause__ = OSError(28, "No space left on device")
    assert not dd._archive_at_fault(disk)


def test_every_blocked_install_path_is_an_install_path_error(tmp_path):
    (tmp_path / "data").write_text("a file")
    (tmp_path / "game.exe").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "game.exe")
    for relative, directory in (
        ("data/a.pak", False),  # a file where a parent folder goes
        ("data", True),  # a file where a folder goes
        ("game.exe", False),  # a folder where a file goes
        ("link/a.pak", False),  # a symlink in the path
    ):
        with pytest.raises(dd.InstallPathError):
            dd._safe_destination_path(tmp_path, relative, directory=directory)
    with pytest.raises(dd.DirectError) as escaped:
        dd._safe_destination_path(tmp_path, "../outside", directory=False)
    assert not isinstance(escaped.value, dd.InstallPathError)


def _damaged_deflate() -> bytes:
    """A zip whose one member's deflate stream is broken but whose file hash we declare."""
    good = _zip({"game.exe": bytes(range(256)) * 64})
    start = good.index(b"game.exe") + len(b"game.exe")  # end of the local header's name
    raw = bytearray(good)
    for i in range(start + 4, start + 40):
        raw[i] ^= 0xFF
    return bytes(raw)


def test_a_broken_deflate_stream_is_a_plain_unpack_error_and_drops_the_archive(server, tmp_path):
    """zlib.error escaped as a raw crash (audit 11-30 P02 F7); it means the archive is bad."""
    archive = _damaged_deflate()
    s = server({"/g.zip": archive})
    with pytest.raises(dd.DirectError, match="cannot extract"):
        dd.sync(_plan(s, archive), tmp_path)
    assert not _cached(tmp_path)


def test_an_unsupported_compression_method_is_a_plain_unpack_error(server, tmp_path, monkeypatch):
    archive = _zip({"game.exe": b"MZ" * 100})
    s = server({"/g.zip": archive})

    def unsupported(*_a, **_k):
        raise NotImplementedError("That compression method is not supported")

    monkeypatch.setattr(dd.zipfile.ZipFile, "open", unsupported)
    with pytest.raises(dd.DirectError, match="cannot extract"):
        dd.sync(_plan(s, archive), tmp_path)
