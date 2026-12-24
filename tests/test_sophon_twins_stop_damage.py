# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Three edges of the chunked (Sophon) downloads.

* An update that only changes the case of a file name keeps that file on a drive that ignores
  case, where the old name and the new one are the same file (#2812).
* Stop works while a resumed predownload checks the chunks it already has (#2813).
* A chunk that arrives damaged is fetched again, like a damaged manifest, before the download
  fails (#2814).
"""

from __future__ import annotations

import os

import pytest
from test_sophon import Build, servers
from test_sophon_superseded import GAME_OLD, _pkg

from nadare.core import sophon
from nadare.core.events import Cancel, Cancelled

__all__ = ["servers"]  # the fixture, imported for pytest

DATA = b"n" * 250


def _update_with_new_case(servers, root, *, one_file: bool) -> None:
    old = Build({"Data/a.bin": DATA, "game.exe": b"v1"})
    new = Build({"Data/A.bin": DATA, "game.exe": b"v2"})
    servers(old)
    servers(new)
    sophon.sync_package(_pkg(old, "zzz-3.2.0", GAME_OLD), root)
    if one_file:
        # A hard link stands in for a drive that ignores case: two names, one file.
        (root / "Data/A.bin").hardlink_to(root / "Data/a.bin")
    sophon.sync_package(_pkg(new, "zzz-3.3.0", GAME_OLD), root)


def test_a_file_whose_name_only_changed_case_stays(servers, tmp_path):
    _update_with_new_case(servers, tmp_path, one_file=True)
    # Removing the old name on such a drive removes the new version's file.
    assert (tmp_path / "Data/a.bin").exists()
    assert (tmp_path / "Data/A.bin").read_bytes() == DATA
    ledger = (tmp_path / sophon.STATE_DIR / "sophon-zzz-3.3.0.files").read_text()
    assert ledger.splitlines() == ["Data/A.bin", "game.exe"]


def test_where_case_matters_the_old_spelling_still_goes(servers, tmp_path):
    _update_with_new_case(servers, tmp_path, one_file=False)
    assert not (tmp_path / "Data/a.bin").exists()
    assert (tmp_path / "Data/A.bin").read_bytes() == DATA


def test_dropping_a_package_keeps_a_file_another_one_lists_in_other_case(servers, tmp_path):
    base = Build({"Voice/a.bin": DATA})
    pack = Build({"Voice/A.bin": DATA, "Voice/only.bin": b"p" * 50})
    servers(base)
    servers(pack)
    sophon.sync_package(_pkg(base, "zzz-1-audio-en-us"), tmp_path)
    (tmp_path / "Voice/A.bin").hardlink_to(tmp_path / "Voice/a.bin")
    sophon.sync_package(_pkg(pack, "zzz-1-audio-ja-jp"), tmp_path)
    keep = ["zzz-1-audio-en-us"]
    assert sophon.retire_packages(tmp_path, r"zzz-1-audio-.*", keep) == ["zzz-1-audio-ja-jp"]
    assert (tmp_path / "Voice/A.bin").exists()
    assert not (tmp_path / "Voice/only.bin").exists()


def test_stop_works_while_a_predownload_checks_what_it_has(servers, tmp_path, monkeypatch):
    build = Build({"f.bin": os.urandom(1000)})
    servers(build)
    cache = tmp_path / "cache"
    sophon.predownload_package(build.package(), tmp_path / "game", cache)
    cancel = Cancel()
    checked = []
    real = sophon._read_cached_chunk

    def reading(path, chunk):
        checked.append(path)
        cancel.cancel()
        return real(path, chunk)

    monkeypatch.setattr(sophon, "_read_cached_chunk", reading)
    with pytest.raises(Cancelled):
        sophon.predownload_package(build.package(), tmp_path / "game", cache, cancel=cancel)
    assert len(checked) == 1


def _damage(monkeypatch, times: int) -> list[str]:
    """Spoil the first ``times`` chunk bodies; returns the chunk addresses asked for."""
    asked: list[str] = []
    real = sophon._fetch_bytes

    def fetch(pool, url, limit, cancel=None):
        body = real(pool, url, limit, cancel)
        if "/chunks/" not in url:
            return body
        asked.append(url)
        return body[:-1] + bytes([body[-1] ^ 0xFF]) if len(asked) <= times else body

    monkeypatch.setattr(sophon, "_fetch_bytes", fetch)
    monkeypatch.setattr(sophon, "_DAMAGED_BACKOFF", 0.0, raising=False)
    return asked


def test_an_install_fetches_a_damaged_chunk_again(servers, tmp_path, monkeypatch):
    build = Build({"f.bin": DATA[:90]})
    servers(build)
    asked = _damage(monkeypatch, 1)
    sophon.sync_package(build.package(), tmp_path)
    assert (tmp_path / "f.bin").read_bytes() == DATA[:90]
    assert len(asked) == 2


def test_a_predownload_fetches_a_damaged_chunk_again(servers, tmp_path, monkeypatch):
    build = Build({"f.bin": DATA[:90]})
    servers(build)
    asked = _damage(monkeypatch, 1)
    pkg = build.package()
    sophon.predownload_package(pkg, tmp_path / "game", tmp_path / "cache")
    assert sophon.predownload_ready(pkg, tmp_path / "cache")
    assert len(asked) == 2


def test_a_chunk_that_stays_damaged_fails_the_install(servers, tmp_path, monkeypatch):
    build = Build({"f.bin": DATA[:90]})
    servers(build)
    asked = _damage(monkeypatch, 99)
    with pytest.raises(sophon.SophonError, match="chunk"):
        sophon.sync_package(build.package(), tmp_path)
    assert len(asked) == 3
    assert not (tmp_path / sophon.STATE_DIR / "sophon-game.done").exists()
