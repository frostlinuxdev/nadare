# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Compiled locale folders nobody uses any more are swept (#2698)."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from nadare.core import leftovers, paths, pvlocales

DAY = 24 * 3600
KEY = "0123456789abcdef0123"


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(paths, "runners_dir", lambda: tmp_path / "runners")
    folder = tmp_path / "cache" / pvlocales.FOLDER
    folder.mkdir(parents=True)
    return folder


def _make(path, age):
    (path / "en_US.UTF-8").mkdir(parents=True)
    (path / "en_US.UTF-8" / "LC_CTYPE").write_bytes(b"x" * 100)
    when = time.time() - age
    os.utime(path, (when, when))
    return path


def _sweep(tmp_path):
    return leftovers.sweep(temp_dir=tmp_path / "none").removed


def test_a_killed_compile_goes_after_a_day(base, tmp_path):
    old = _make(base / ".new-abcd_123", 2 * DAY)
    fresh = _make(base / ".new-efgh5678", 60)
    assert _sweep(tmp_path) == [old]
    assert fresh.is_dir()


def test_a_kept_folder_goes_only_when_long_unused(base, tmp_path):
    unused = _make(base / KEY, 61 * DAY)
    used = _make(base / KEY[::-1], 59 * DAY)
    other = _make(base / "mine", 400 * DAY)
    target = _make(tmp_path / "target", 400 * DAY)
    link = base / ("a" * 20)
    link.symlink_to(target)
    assert _sweep(tmp_path) == [unused]
    for kept in (used, other, target, link):
        assert kept.exists()


def test_the_folder_of_earlier_versions_is_swept_too(base, tmp_path):
    unused = _make(tmp_path / "cache/sandbox-cache" / pvlocales.FOLDER / KEY, 61 * DAY)
    assert _sweep(tmp_path) == [unused]


def test_a_linked_base_folder_is_not_followed(base, tmp_path):
    base.rmdir()
    outside = tmp_path / "outside"
    theirs = _make(outside / KEY, 400 * DAY)
    base.symlink_to(outside)
    assert _sweep(tmp_path) == []
    assert theirs.is_dir()


@pytest.mark.parametrize("nothing_missing", [False, True])
def test_a_launch_that_uses_a_folder_keeps_it(base, tmp_path, monkeypatch, nothing_missing):
    tool = tmp_path / "pv-locale-gen"
    tool.write_text("#!/bin/sh\n")
    monkeypatch.setattr(pvlocales, "locale_gen_tool", lambda: tool)
    monkeypatch.setattr(pvlocales, "host_glibc", lambda: (2, 41))
    monkeypatch.setattr(pvlocales, "runtime_glibc", lambda: (2, 41))
    monkeypatch.setattr(pvlocales, "_in_flatpak", lambda: False)

    def compile_locales(argv, **kwargs):
        if nothing_missing:
            return subprocess.CompletedProcess(argv, 0, "", "")
        (Path(argv[argv.index("--output-dir") + 1]) / "en_US.UTF-8").mkdir()
        return subprocess.CompletedProcess(argv, 72, "", "")

    def launch():
        return pvlocales.prepare({"LANG": "en_GB.UTF-8"}, base.parent, run=compile_locales)

    first = launch()
    (folder,) = base.iterdir()
    when = time.time() - 100 * DAY
    os.utime(folder, (when, when))
    assert launch() == first
    assert _sweep(tmp_path) == []
    assert folder.is_dir()
