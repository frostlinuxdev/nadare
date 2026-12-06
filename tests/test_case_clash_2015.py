# SPDX-License-Identifier: GPL-3.0-or-later
"""#2015 (audit 11-30 P02 F1): names differing only in case, on a folder that ignores case.

On exFAT (a Steam Deck SD card), NTFS or a casefold folder, ``Data/a.bin`` and ``data/a.bin``
are one file: one of them was silently lost, and the receipt still said complete (loose files
were fetched again on every sync instead). Such a pair is now refused with both names, but
only where the folder really ignores case; on a normal Linux folder both files are kept.
"""

from __future__ import annotations

import hashlib
import io
import os
import zipfile

import pytest
from _httpserver import Server

from nadare.core import directdl as dd


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in members.items():
            zf.writestr(name, body)
    return buf.getvalue()


def _files_plan(url: str, bodies: dict[str, bytes]) -> dd.Plan:
    return dd.Plan(
        "T",
        "1",
        files=tuple(
            dd.RemoteFile(name, f"{url}/{name}", len(body), md5=hashlib.md5(body).hexdigest())
            for name, body in bodies.items()
        ),
    )


def test_a_normal_linux_folder_tells_case_apart_and_the_probe_leaves_nothing(tmp_path):
    before = sorted(os.listdir(tmp_path))
    assert dd._case_insensitive(tmp_path) is False
    assert sorted(os.listdir(tmp_path)) == before


def test_the_probe_sees_a_folder_that_ignores_case(tmp_path, monkeypatch):
    real = os.path.lexists
    monkeypatch.setattr(
        dd.os.path,
        "lexists",
        lambda p: real(p) or real(os.path.join(os.path.dirname(p), os.path.basename(p).swapcase())),
    )
    assert dd._case_insensitive(tmp_path) is True
    assert not [n for n in os.listdir(tmp_path) if "case" in n.lower()]


def test_a_missing_folder_is_not_judged(tmp_path):
    assert dd._case_insensitive(tmp_path / "nope") is False


def test_a_zip_with_a_case_pair_is_refused_where_case_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "_case_insensitive", lambda folder: True)
    src = tmp_path / "p.zip"
    src.write_bytes(_zip({"Data/a.bin": b"one", "data/A.bin": b"two"}))
    with pytest.raises(dd.DirectError) as caught:
        dd._extract_zip_to(src, tmp_path / "out")
    assert "Data/a.bin" in str(caught.value) and "data/A.bin" in str(caught.value)


def test_a_zip_with_a_case_pair_keeps_both_on_a_normal_folder(tmp_path):
    src = tmp_path / "p.zip"
    src.write_bytes(_zip({"Data/a.bin": b"one", "data/A.bin": b"two"}))
    got = dd._extract_zip_to(src, tmp_path / "out")
    assert sorted(got) == ["Data/a.bin", "data/A.bin"]
    assert (tmp_path / "out" / "data" / "A.bin").read_bytes() == b"two"


def test_a_zip_without_a_case_pair_never_probes(tmp_path, monkeypatch):
    def boom(folder):
        raise AssertionError("probed")

    monkeypatch.setattr(dd, "_case_insensitive", boom)
    src = tmp_path / "p.zip"
    src.write_bytes(_zip({"Data/a.bin": b"one", "Data/": b"", "Data/b.bin": b"two"}))
    assert sorted(dd._extract_zip_to(src, tmp_path / "out")) == ["Data/a.bin", "Data/b.bin"]


def test_loose_files_with_a_case_pair_are_refused_before_any_request(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "_case_insensitive", lambda folder: True)
    bodies = {"A.pak": b"one", "a.pak": b"two"}
    server = Server({f"/{name}": body for name, body in bodies.items()})
    try:
        with pytest.raises(dd.DirectError, match="differ only in case"):
            dd.sync(_files_plan(server.url, bodies), tmp_path)
        assert not [r for r in server.requests if r.endswith(".pak")]
    finally:
        server.close()


def test_loose_files_with_a_case_pair_install_on_a_normal_folder(tmp_path):
    bodies = {"A.pak": b"one", "a.pak": b"two"}
    server = Server({f"/{name}": body for name, body in bodies.items()})
    try:
        dd.sync(_files_plan(server.url, bodies), tmp_path)
    finally:
        server.close()
    assert (tmp_path / "A.pak").read_bytes() == b"one"
    assert (tmp_path / "a.pak").read_bytes() == b"two"
