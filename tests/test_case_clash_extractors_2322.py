# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 security 9: the 7z, slices and streamed extractors refuse a case-only name pair too.

The zip extractor and loose files already did (#2015). On a folder that ignores case
(exFAT, NTFS, casefold) ``Data/a.bin`` and ``data/A.bin`` are one file, so one would be lost
while the record said complete. The pair is refused before anything is written there; on a
normal Linux folder both files are kept.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from _httpserver import Server

from nadare.core import directdl as dd

SEVENZ = Path(__file__).parent / "fixtures" / "sevenz" / "casepair.7z"  # Data/a.bin, data/A.bin
PAIR = {"Data/a.bin": b"one", "data/A.bin": b"two", "solo.bin": b"three"}


@pytest.fixture
def server():
    made: list[Server] = []

    def make(objects):
        made.append(Server(objects))
        return made[-1]

    yield make
    for s in made:
        s.close()


@pytest.fixture
def ignores_case(monkeypatch):
    probed: list[Path] = []

    def probe(folder):
        probed.append(Path(folder))
        return True

    monkeypatch.setattr(dd, "_case_insensitive", probe)
    return probed


def _files(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and p.relative_to(root).parts[0] not in (dd.STATE_DIR, dd.DL_DIR)
    )


def _slices() -> tuple[bytes, tuple[dd.Member, ...]]:
    blob, members, offset = b"", [], 0
    for name, body in PAIR.items():
        members.append(dd.Member(name, offset, len(body), md5=hashlib.md5(body).hexdigest()))
        blob += body
        offset += len(body)
    return blob, tuple(members)


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    dest = tmp_path / "game"
    work = dest / dd.DL_DIR
    work.mkdir(parents=True)
    return dest, work


def test_a_7z_with_a_case_pair_is_refused(tmp_path, ignores_case):
    dest, work = _dirs(tmp_path)
    with pytest.raises(dd.DirectError, match="differ only in case") as caught:
        dd._extract_7z_into_dest(SEVENZ, dest, work, None)
    assert "Data/a.bin" in str(caught.value) and "data/A.bin" in str(caught.value)
    assert _files(dest) == []
    assert dest in ignores_case


def test_a_7z_in_volumes_with_a_case_pair_is_refused(tmp_path, ignores_case):
    dest, work = _dirs(tmp_path)
    blob = SEVENZ.read_bytes()
    volumes = [tmp_path / "g.7z.001", tmp_path / "g.7z.002"]
    volumes[0].write_bytes(blob[:40])
    volumes[1].write_bytes(blob[40:])
    with pytest.raises(dd.DirectError, match="differ only in case"):
        dd._extract_7z_into_dest(dd._JoinedFile(volumes), dest, work, None)
    assert _files(dest) == []


def test_a_7z_with_a_case_pair_keeps_both_on_a_normal_folder(tmp_path):
    dest, work = _dirs(tmp_path)
    got = dd._extract_7z_into_dest(SEVENZ, dest, work, None)
    assert sorted(got) == sorted(PAIR)
    assert (dest / "data/A.bin").read_bytes() == b"two"


def test_a_streamed_7z_with_a_case_pair_is_refused(tmp_path, server, ignores_case):
    blob = SEVENZ.read_bytes()
    s = server({"/g.7z": blob})
    src = dd.RemoteFile("g.7z", s.url + "/g.7z", len(blob))
    plan = dd.Plan("T", "1", archives=(dd.Archive("g", src, unwrap=("7z",), stream=True),))
    with pytest.raises(dd.DirectError, match="differ only in case"):
        dd.sync(plan, tmp_path / "game")
    assert _files(tmp_path / "game") == []


def test_slices_with_a_case_pair_are_refused(tmp_path, ignores_case):
    blob, members = _slices()
    dest, work = _dirs(tmp_path)
    pack = tmp_path / "pack.bin"
    pack.write_bytes(blob)
    with pytest.raises(dd.DirectError, match="differ only in case"):
        dd._extract_slices_into_dest(pack, members, dest, work)
    assert _files(dest) == []


def test_slices_with_a_case_pair_keep_both_on_a_normal_folder(tmp_path):
    blob, members = _slices()
    dest, work = _dirs(tmp_path)
    pack = tmp_path / "pack.bin"
    pack.write_bytes(blob)
    assert sorted(dd._extract_slices_into_dest(pack, members, dest, work)) == sorted(PAIR)


def test_streamed_slices_with_a_case_pair_are_refused_before_any_request(tmp_path, ignores_case):
    blob, members = _slices()
    dest, work = _dirs(tmp_path)
    src = dd.RemoteFile("pack.bin", "https://example.invalid/pack.bin", len(blob))
    archive = dd.Archive("p", src, unwrap=("slices",), members=members)
    plan = dd.Plan("T", "1", archives=(archive,))
    with pytest.raises(dd.DirectError, match="differ only in case"):
        dd._stream_slices_archive(plan, archive, dest, work, emit=None, cancel=None)
    assert _files(dest) == []


def test_a_streamed_zip_with_a_case_pair_is_refused(tmp_path, server, ignores_case):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in PAIR.items():
            zf.writestr(name, body)
    blob = buf.getvalue()
    s = server({"/g.zip": blob})
    src = dd.RemoteFile("g.zip", s.url + "/g.zip", len(blob))
    plan = dd.Plan("T", "1", archives=(dd.Archive("g", src, unwrap=("zip",), stream=True),))
    with pytest.raises(dd.DirectError, match="differ only in case"):
        dd.sync(plan, tmp_path / "game")
    assert _files(tmp_path / "game") == []
