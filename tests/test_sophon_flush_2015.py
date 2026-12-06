# SPDX-License-Identifier: GPL-3.0-or-later
"""#2015 (audit 11-30 P04 F4): installed data reaches the disk before "done" is written.

A fresh Sophon install wrote tens of gigabytes without any flush, then wrote the "package
done" marker (and a predownload its "ready" receipt) with an fsync. After a power cut the
marker could survive while the data it vouches for did not. One flush of the install's
filesystem now runs before the marker. It is one call, not an fsync per file, so the
install is not slowed by thousands of small waits.
"""

from __future__ import annotations

import pytest

zstandard = pytest.importorskip("zstandard")

from test_sophon import Build, servers  # noqa: E402, F401 - the fixture is used by name

from nadare.core import atomicfile, sophon  # noqa: E402


def _recording(monkeypatch, check):
    seen = []

    def fake(fd):
        seen.append(check())
        return 0

    monkeypatch.setattr(atomicfile, "_libc_syncfs", fake)
    return seen


def test_the_real_flush_works_on_a_folder(tmp_path):
    (tmp_path / "a").write_bytes(b"x" * 4096)
    assert atomicfile.sync_filesystem(tmp_path) is True


def test_a_missing_folder_or_a_failing_flush_is_not_an_error(tmp_path, monkeypatch):
    assert atomicfile.sync_filesystem(tmp_path / "nope") is False
    monkeypatch.setattr(atomicfile, "_libc_syncfs", lambda fd: -1)
    assert atomicfile.sync_filesystem(tmp_path) is False

    def broken(fd):
        raise OSError("no syncfs")

    monkeypatch.setattr(atomicfile, "_libc_syncfs", broken)
    assert atomicfile.sync_filesystem(tmp_path) is False


def test_an_install_flushes_once_before_the_done_marker(servers, tmp_path, monkeypatch):  # noqa: F811
    files = {f"d/f{i}.bin": bytes([i]) * 300 for i in range(6)}
    build = Build(files, chunk_size=100)
    servers(build)
    pkg = build.package()
    seen = _recording(
        monkeypatch,
        lambda: (
            sophon.is_done(pkg, tmp_path),
            all((tmp_path / name).read_bytes() == body for name, body in files.items()),
        ),
    )
    sophon.sync_package(pkg, tmp_path, workers=1)
    assert seen == [(False, True)]  # one flush, every file written, marker not yet there
    assert sophon.is_done(pkg, tmp_path)


def test_a_failing_flush_does_not_fail_the_install(servers, tmp_path, monkeypatch):  # noqa: F811
    build = Build({"a.bin": b"a" * 250}, chunk_size=100)
    servers(build)
    monkeypatch.setattr(atomicfile, "_libc_syncfs", lambda fd: -1)
    sophon.sync_package(build.package(), tmp_path, workers=1)
    assert sophon.is_done(build.package(), tmp_path)


def test_a_predownload_flushes_its_cache_before_the_ready_receipt(servers, tmp_path, monkeypatch):  # noqa: F811
    build = Build({"a.bin": b"a" * 250, "b.bin": b"b" * 120}, chunk_size=100)
    servers(build)
    pkg = build.package()
    root = tmp_path / "game"
    root.mkdir()
    cache = tmp_path / "cache"
    seen = _recording(monkeypatch, lambda: sophon.predownload_ready(pkg, cache))
    sophon.predownload_package(pkg, root, cache, workers=1)
    assert seen == [False]
    assert sophon.predownload_ready(pkg, cache)
