# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The rail installer checks the free space for what it is about to write, before writing it."""

from __future__ import annotations

import pytest
from _rail_fixtures import Repo

from nadare.core import diskspace, railrepo
from nadare.core.backends import BackendError

OLD = {"game\\a.dat": b"a" * 4000, "game\\b.dat": b"b" * 3000}
NEW = {"game\\a.dat": b"A" * 9000, "game\\b.dat": b"b" * 3000}


def _install(files, dest):
    repo = Repo(files)
    fetched: list[str] = []

    def fetch(url, size, md5):
        fetched.append(url)
        return repo.fetch(url, size, md5)

    result = railrepo.install(railrepo.repositories(repo.version_info()), dest, fetch=fetch)
    return result, fetched


def test_a_full_drive_is_refused_before_anything_is_replaced(tmp_path, monkeypatch):
    _install(OLD, tmp_path)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 5000)
    with pytest.raises(BackendError, match="Not enough disk space") as caught:
        _install(NEW, tmp_path)
    assert caught.value.code == 4
    assert (tmp_path / "game/a.dat").read_bytes() == OLD["game\\a.dat"]
    assert not (tmp_path / railrepo._PARTIAL_DIR).exists()


def test_a_current_folder_needs_no_space(tmp_path, monkeypatch):
    _install(OLD, tmp_path)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 0)
    result, _fetched = _install(OLD, tmp_path)
    assert result.kept == 2 and result.downloaded == 0


def test_replaced_files_count_only_for_what_they_grow(tmp_path, monkeypatch):
    _install({"game\\a.dat": b"a" * 90_000, "game\\b.dat": b"b" * 90_000}, tmp_path)
    # One new file beside its old copy at a time (100 000), and 2 x 10 000 of growth.
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 130_000)
    grown = {"game\\a.dat": b"A" * 100_000, "game\\b.dat": b"B" * 100_000}
    result, _fetched = _install(grown, tmp_path)
    assert result.downloaded == 2
