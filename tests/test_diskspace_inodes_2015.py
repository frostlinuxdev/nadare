# SPDX-License-Identifier: GPL-3.0-or-later
"""#2015 (audit 11-30 P01 F6): the space check also counts free file entries (inodes).

Direct installs are often hundreds of thousands of small files. On a filesystem with few
inodes (an image file, a small volume, some NAS shares) the byte check passed and the
install died near the end with "no space left", at the same file on every retry. A plan
that writes more new files than the filesystem can still create is now refused first.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
from _httpserver import Server
from test_sophon import Build, servers  # noqa: F401 - the fixture is used by name

from nadare.core import directdl as dd
from nadare.core import diskspace, sophon
from nadare.core.backends import BackendError


def _fs(free_inodes: int, total_inodes: int = 1_000_000):
    return lambda _path: SimpleNamespace(
        f_bavail=10**9,
        f_frsize=4096,
        f_favail=free_inodes,
        f_ffree=free_inodes,
        f_files=total_inodes,
        f_flag=0,
        f_bsize=4096,
        f_blocks=10**9,
        f_bfree=10**9,
        f_namemax=255,
    )


def test_too_few_free_inodes_are_refused_with_the_mount_and_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(diskspace.os, "statvfs", _fs(10))
    with pytest.raises(BackendError) as caught:
        diskspace.check_files(tmp_path, 5000)
    assert caught.value.code == 4
    text = str(caught.value)
    assert "5,000" in text and "10" in text and "inodes" in text


def test_enough_free_inodes_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(diskspace.os, "statvfs", _fs(5000))
    diskspace.check_files(tmp_path, 5000)


def test_a_filesystem_without_a_fixed_inode_count_is_not_judged(tmp_path, monkeypatch):
    """btrfs and many FUSE filesystems report zero inodes in all: there is no such limit."""
    monkeypatch.setattr(diskspace.os, "statvfs", _fs(0, total_inodes=0))
    diskspace.check_files(tmp_path, 10**6)


def test_nothing_to_write_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(diskspace.os, "statvfs", _fs(0))
    diskspace.check_files(tmp_path, 0)


def _files_plan(url: str, bodies: dict[str, bytes]) -> dd.Plan:
    return dd.Plan(
        "T",
        "1",
        files=tuple(
            dd.RemoteFile(name, f"{url}/{name}", len(body), md5=hashlib.md5(body).hexdigest())
            for name, body in bodies.items()
        ),
    )


def test_a_files_plan_is_refused_before_any_request(tmp_path, monkeypatch):
    bodies = {f"f{i}.bin": bytes([i]) * 50 for i in range(3)}
    server = Server({f"/{name}": body for name, body in bodies.items()})
    try:
        monkeypatch.setattr(diskspace.os, "statvfs", _fs(2))
        with pytest.raises(BackendError, match="inodes"):
            dd.sync(_files_plan(server.url, bodies), tmp_path)
        assert not [r for r in server.requests if r.endswith(".bin")]
    finally:
        server.close()


def test_replacing_existing_files_needs_no_new_inodes(tmp_path, monkeypatch):
    """A changed file is swapped in by a rename, which frees the old entry."""
    bodies = {f"f{i}.bin": bytes([i]) * 50 for i in range(3)}
    for name in bodies:
        (tmp_path / name).write_bytes(b"old")
    server = Server({f"/{name}": body for name, body in bodies.items()})
    try:
        monkeypatch.setattr(diskspace.os, "statvfs", _fs(0))
        dd.sync(_files_plan(server.url, bodies), tmp_path)
    finally:
        server.close()
    assert all((tmp_path / name).read_bytes() == body for name, body in bodies.items())


def test_a_fresh_sophon_install_is_refused_first(servers, tmp_path, monkeypatch):  # noqa: F811
    build = Build({f"d/f{i}.bin": bytes([i]) * 300 for i in range(4)}, chunk_size=100)
    servers(build)
    monkeypatch.setattr(diskspace.os, "statvfs", _fs(3))
    with pytest.raises(BackendError, match="inodes"):
        sophon.sync_package(build.package(), tmp_path, workers=1)
    assert not list(tmp_path.rglob("*.bin"))
