# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Stop while packs are checked, unreadable files, and files with the same content.

* Checking installed packs reads tens of GB. Stop has to end that read, not wait for it.
* A file that cannot be read counts as damaged and is fetched again; it does not end the check.
* A full disk while a packed file is unpacked keeps the finished download.
* Two files with the same content share one name in the predownload cache. They are fetched once,
  and the update works for both.
* A pack that only changes the case of a file name keeps that file on a drive that ignores case.
"""

from __future__ import annotations

import errno
import hashlib
import threading
import zlib
from pathlib import Path

import pytest
from test_directdl_packed_1557 import DATA, PACKED, _file, _plan, cdn
from test_directdl_stream_hash import content, make_zip, server, zip_plan

from nadare.core import archivepins
from nadare.core import directdl as dd
from nadare.core.events import Cancel, Cancelled

__all__ = ["cdn", "server"]  # the fixtures, imported for pytest


def _stop_at_first_read(monkeypatch, cancel: Cancel) -> list[Path]:
    """Press Stop when the first file's CRC is read; returns the files that were read."""
    reads: list[Path] = []
    real = dd._crc32_file

    def reading(path, *args, **kwargs):
        reads.append(Path(path))
        cancel.cancel()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(dd, "_crc32_file", reading)
    return reads


def test_stop_ends_the_check_of_an_installed_pack(server, tmp_path, monkeypatch):
    blob = make_zip(content())
    plan = zip_plan(server({"/g.zip": blob}).url + "/g.zip", blob)
    dd.sync(plan, tmp_path)
    cancel = Cancel()
    reads = _stop_at_first_read(monkeypatch, cancel)
    with pytest.raises(Cancelled):
        dd.plan_missing(plan, tmp_path, cancel=cancel)
    assert len(reads) == 1


def test_stop_ends_the_check_before_the_next_pack(server, tmp_path):
    blob = make_zip(content())
    plan = zip_plan(server({"/g.zip": blob}).url + "/g.zip", blob)
    dd.sync(plan, tmp_path)
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        dd.plan_missing(plan, tmp_path, cancel=cancel)


def test_stop_ends_the_check_of_a_pack_kept_over_a_version_change(tmp_path):
    data = b"s" * 5000
    member = dd.Member("data/a.bin", 0, len(data), md5=hashlib.md5(data).hexdigest())
    source = dd.RemoteFile("p.pak", "http://unused/p", len(data), md5=member.md5)
    archive = dd.Archive("p", source, unwrap=("slices",), members=(member,))
    (tmp_path / "data").mkdir()
    (tmp_path / "data/a.bin").write_bytes(data)
    dd._write_done(dd.Plan("T", "1", archives=(archive,)), archive, tmp_path, ["data/a.bin"])
    update = dd.Plan("T", "2", archives=(archive,))
    cancel = Cancel()

    class StopsLate(Cancel):
        """Stop arrives while the member is read, after every check before it."""

        def __init__(self):
            super().__init__()
            self.asked = 0

        def raise_if_cancelled(self):
            self.asked += 1
            if self.asked > 1:
                cancel.cancel()
            cancel.raise_if_cancelled()

    with pytest.raises(Cancelled):
        dd.plan_missing(update, tmp_path, cancel=StopsLate())
    assert dd.plan_missing(update, tmp_path) == ([], [])


def test_stop_ends_the_look_at_what_a_resumed_zip_already_installed(server, tmp_path, monkeypatch):
    blob = make_zip(content())
    plan = zip_plan(server({"/g.zip": blob}).url + "/g.zip", blob)
    for name, data in content().items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    cancel = Cancel()
    reads = _stop_at_first_read(monkeypatch, cancel)
    with pytest.raises(Cancelled):
        dd.sync(plan, tmp_path, cancel=cancel)
    assert len(reads) == 1


def test_stop_ends_the_check_of_the_archive_a_patch_starts_from(tmp_path, monkeypatch):
    base = tmp_path / dd.STATE_DIR / "old"
    base.parent.mkdir()
    base.write_bytes(b"a" * 100)
    source = dd.RemoteFile("g", "http://unused/g", 1)
    archive = dd.Archive("g", source, chain=dd.PatchChain(f"{dd.STATE_DIR}/old", "A", ("B",)))
    monkeypatch.setattr(dd.xdelta, "find", lambda: "xdelta")
    cancel = Cancel()
    _stop_at_first_read(monkeypatch, cancel)
    with pytest.raises(Cancelled):
        dd._apply_xdelta_chain(archive, tmp_path, tmp_path, [base], emit=None, cancel=cancel)


def test_stop_ends_the_check_of_a_download_against_its_checksum_list(tmp_path):
    path = tmp_path / "part"
    path.write_bytes(b"p" * 4096)
    block = hashlib.sha256(b"p" * 1024).digest()
    part = archivepins.PinPart(url="http://unused/p", size=4096, blocks=(block,) * 4)
    archivepins.verify_file(path, part, 1024)
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        archivepins.verify_file(path, part, 1024, cancel=cancel)


def test_an_unreadable_installed_file_counts_as_damaged(server, tmp_path, monkeypatch):
    blob = make_zip(content())
    plan = zip_plan(server({"/g.zip": blob}).url + "/g.zip", blob)
    dd.sync(plan, tmp_path)

    def broken(path, *args, **kwargs):
        raise OSError(errno.EIO, "Input/output error", str(path))

    monkeypatch.setattr(dd, "_crc32_file", broken)
    assert dd.plan_missing(plan, tmp_path) == ([], list(plan.archives))


def test_a_full_disk_while_unpacking_keeps_the_finished_download(cdn, tmp_path, monkeypatch):
    srv = cdn({"/v57/1.gz": PACKED})
    plan = _plan(_file(srv.url + "/v57/1.gz"))
    real = dd._unpack

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(dd, "_unpack", full)
    with pytest.raises(dd.DirectError):
        dd.sync(plan, tmp_path)
    assert (tmp_path / f"bin/game.dll{dd.PACKED_SUFFIX}").read_bytes() == PACKED
    monkeypatch.setattr(dd, "_unpack", real)
    srv.requests.clear()
    dd.sync(plan, tmp_path)
    assert (tmp_path / "bin/game.dll").read_bytes() == DATA
    assert srv.requests == []


def _twins(url: str, data: bytes, names: str = "abcd") -> dd.Plan:
    md5 = hashlib.md5(data).hexdigest()
    return dd.Plan(
        "T", "2",
        files=tuple(
            # The case of the hash differs between publishers' lists; the content does not.
            dd.RemoteFile(
                f"{n}.bin", f"{url}/{n}", len(data), md5=md5.upper() if n == "b" else md5
            )
            for n in names
        ),
    )


def test_files_with_the_same_content_are_fetched_ahead_once(cdn, tmp_path):
    data = hashlib.shake_256(b"twin").digest(200_000)
    srv = cdn({f"/{n}": data for n in "abcd"})
    plan = _twins(srv.url, data)
    result = dd.predownload(plan, tmp_path / "game", tmp_path / "cache", workers=4)
    assert result == {"bytes": len(data), "files": 1}
    assert [r for r in srv.requests if not r.startswith("HEAD")] == ["/a"]
    assert dd.cached_file(tmp_path / "cache", plan.files[0]).read_bytes() == data
    assert dd.predownload_ready(plan, tmp_path / "cache")


def test_the_update_installs_every_file_that_shares_one_cached_copy(cdn, tmp_path, monkeypatch):
    """Both workers check the shared copy before either moves it into place."""
    data = hashlib.shake_256(b"twin").digest(50_000)
    srv = cdn({f"/{n}": data for n in "ab"})
    plan = _twins(srv.url, data, "ab")
    cache = tmp_path / "cache"
    dd.predownload(plan, tmp_path / "game", cache)
    both = threading.Barrier(2, timeout=5)
    real = dd._take_cached_file

    def together(*args, **kwargs):
        both.wait()
        real(*args, **kwargs)

    monkeypatch.setattr(dd, "_take_cached_file", together)
    dd.sync(plan, tmp_path / "game", chunk_cache=cache, workers=2)
    assert (tmp_path / "game/a.bin").read_bytes() == data
    assert (tmp_path / "game/b.bin").read_bytes() == data


def test_stop_ends_the_check_a_predownload_starts_with(tmp_path, monkeypatch):
    data = b"i" * 5000
    plan = _twins("http://unused", data, "a")
    (tmp_path / "game").mkdir()
    (tmp_path / "game/a.bin").write_bytes(data)
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        dd.predownload(plan, tmp_path / "game", tmp_path / "cache", cancel=cancel)
    assert not (tmp_path / "cache").exists()


def test_a_file_whose_name_only_changed_case_is_not_removed_as_dropped(tmp_path):
    """On an SD card (exFAT) both names are one file: removing the old one removes the new one.

    A hard link stands in for such a drive: two names, one file."""
    data = b"n" * 300
    old = {"data/a.bin": {"size": len(data), "crc32": f"{zlib.crc32(data):08X}"}}
    source = dd.RemoteFile("g.zip", "http://unused/g", 1)
    plan = dd.Plan("T", "2", archives=(dd.Archive("g", source),))
    (tmp_path / "data").mkdir()
    new = tmp_path / "data/A.bin"
    new.write_bytes(data)
    (tmp_path / "data/a.bin").hardlink_to(new)
    dd._write_done(plan, plan.archives[0], tmp_path, ["data/A.bin"])

    assert dd._prune_dropped_members(plan, tmp_path, old) == 0
    assert (tmp_path / "data/a.bin").exists()

    # On a drive that keeps both names apart, the old copy is a leftover and goes.
    (tmp_path / "data/a.bin").unlink()
    (tmp_path / "data/a.bin").write_bytes(data)
    assert dd._prune_dropped_members(plan, tmp_path, old) == 1
    assert new.read_bytes() == data
