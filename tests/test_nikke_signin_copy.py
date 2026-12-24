# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Saving NIKKE's sign-in either replaces the whole copy or leaves the old one alone."""

from __future__ import annotations

import errno
import os

import pytest

from nadare.backends.nikke import hosts as h


def _storage(folder, text: bytes):
    (folder / "mmkv").mkdir(parents=True)
    (folder / "intl_auth.txt").write_bytes(text * 4000)
    (folder / "mmkv" / "mmkv.default").write_bytes(text)
    (folder / "mmkv" / "mmkv.default.crc").write_bytes(text)
    return folder


def _full_disk(monkeypatch, wanted: bytes):
    """Every write holding ``wanted`` stops half way, as on a disk that just filled up."""
    real = os.fdopen

    class Full:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def write(self, data):
            if wanted in data:
                self._handle.write(data[: len(data) // 2])
                self._handle.flush()
                raise OSError(errno.ENOSPC, "No space left on device")
            return self._handle.write(data)

    def fdopen(fd, mode="r", *args, **kwargs):
        handle = real(fd, mode, *args, **kwargs)
        return Full(handle) if "w" in mode else handle

    monkeypatch.setattr(os, "fdopen", fdopen)


def test_a_full_disk_keeps_the_saved_sign_in(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    h.save_cache(_storage(tmp_path / "one", b"old"), cache)
    newer = _storage(tmp_path / "two", b"new")
    with monkeypatch.context() as patch:
        _full_disk(patch, b"newnew")
        with pytest.raises(OSError):
            h.save_cache(newer, cache)
    assert (cache / "intl_auth.txt").read_bytes() == b"old" * 4000
    assert not [p.name for p in cache.rglob("*") if "tmp" in p.name]


def test_a_full_disk_keeps_the_sign_in_in_the_prefix(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix"
    inside = _storage(prefix / "drive_c" / "intl", b"old")
    cache = tmp_path / "cache"
    h.save_cache(_storage(tmp_path / "two", b"new"), cache)
    with monkeypatch.context() as patch:
        _full_disk(patch, b"newnew")
        with pytest.raises(OSError):
            h.restore_cache(cache, inside, root=prefix)
    assert (inside / "intl_auth.txt").read_bytes() == b"old" * 4000


def test_the_sign_in_itself_is_saved_last(tmp_path, monkeypatch):
    """Its time says which copy is newer: a save cut off before the end must run again."""
    written: list[str] = []
    real = h._write_plain

    def note(path, data, mode):
        written.append(path.name)
        real(path, data, mode)

    monkeypatch.setattr(h, "_write_plain", note)
    h.save_cache(_storage(tmp_path / "one", b"old"), tmp_path / "cache")
    assert written[-1] == "intl_auth.txt"
    assert len(written) == 3


def test_an_odd_expiry_is_no_expiry():
    assert h._expiry({"token_expire_time": "\u00b2"}) is None
    assert h._expiry({"token_expire_time": " 1800000000 "}) == 1_800_000_000
