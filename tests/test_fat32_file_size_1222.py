# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A FAT32 drive holds no file of 4 GiB: say so before the download, not after 4 GiB of it."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from nadare.core import directdl, diskspace, download, friendly, fstype, relocate
from nadare.core.backends import BackendError
from nadare.core.direct_plan import Archive, Member, Plan, RemoteFile

GIB = 1024**3


@pytest.fixture
def drive(tmp_path, monkeypatch):
    """``mount(kind)`` makes ``tmp_path/drive`` look like a drive with that file system."""
    folder = tmp_path / "drive"
    folder.mkdir()

    def mount(kind: str) -> Path:
        table = tmp_path / "mountinfo"
        table.write_text(
            "22 1 259:2 / / rw shared:1 - ext4 /dev/nvme0n1p2 rw\n"
            f"40 22 8:17 / {folder} rw shared:9 - {kind} /dev/sdb1 rw\n"
        )
        monkeypatch.setattr(fstype, "MOUNTINFO", table)
        return folder

    return mount


def _plan(*, files=(), archives=()) -> Plan:
    return Plan(game_tag="t", version="1", files=tuple(files), archives=tuple(archives))


@pytest.mark.parametrize(
    ("kind", "limit"), [("vfat", 2**32 - 1), ("msdos", 2**32 - 1), ("exfat", None), ("ntfs3", None)]
)
def test_only_fat_has_a_limit(drive, kind, limit):
    assert fstype.max_file_size(drive(kind) / "Games" / "new") == limit


def test_the_biggest_allowed_file_passes_and_one_byte_more_does_not(drive):
    root = drive("vfat")
    diskspace.check_file_sizes(root, [("a", 2**32 - 1), ("b", None)])
    diskspace.check_file_sizes(root, [])
    with pytest.raises(BackendError, match=r"FAT32.*big\.pak"):
        diskspace.check_file_sizes(root, [("a", 5), ("data/big.pak", 2**32)])
    diskspace.check_file_sizes(drive("exfat"), [("big", 9 * GIB)])


BIG = RemoteFile(path="data/big.pak", url="https://example.invalid/big", size=5 * GIB)
SMALL = RemoteFile(path="small", url="https://example.invalid/small", size=10)


@pytest.mark.parametrize(
    "plan",
    [
        _plan(files=[SMALL, BIG]),
        _plan(archives=[Archive("client", BIG)]),
        _plan(archives=[Archive("c", BIG, unwrap=("slices",), members=(Member("m", 0, 5 * GIB),))]),
    ],
    ids=["file", "archive", "member"],
)
def test_an_install_is_refused_before_it_writes_a_game_file(drive, monkeypatch, plan):
    root = drive("vfat") / "game"
    root.mkdir()
    monkeypatch.setattr(download, "download", lambda *a, **k: pytest.fail("downloaded"))
    monkeypatch.setattr(download, "http_open", lambda *a, **k: pytest.fail("connected"))
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 900 * GIB)
    with pytest.raises(BackendError, match="FAT32"):
        directdl.sync(plan, root)


def test_a_pack_that_is_never_stored_whole_is_not_refused():
    small = (Member("m", 0, 10),)
    assert directdl._files_on_disk(Archive("c", BIG, unwrap=("slices",), members=small)) == [*small]
    parts = (SMALL, SMALL)
    assert directdl._files_on_disk(Archive("c", BIG, parts=parts)) == [*parts]


def test_a_move_is_refused_before_it_copies(drive, tmp_path, monkeypatch):
    game = tmp_path / "game"
    game.mkdir()
    with open(game / "big.pak", "wb") as handle:
        handle.truncate(2**32)  # sparse: takes no room
    target = drive("vfat") / "Nadare" / "game"
    monkeypatch.setattr(relocate, "_same_device", lambda a, b: False)
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 900 * GIB)
    with pytest.raises(relocate.RelocateError, match="FAT32"):
        relocate.move_tree(game, target)
    assert (game / "big.pak").exists() and not target.parent.exists()


def test_the_error_of_the_drive_itself_is_explained_and_not_retried(tmp_path):
    """The limit of the process stands in for the limit of the drive: the same error."""
    script = tmp_path / "run.py"
    script.write_text(
        f"""
import http.server, resource, sys, threading
from nadare.core import download, friendly
asked = []
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        asked.append(1)
        self.send_response(200)
        self.send_header("Content-Length", str(3 << 20)); self.end_headers()
        try: self.wfile.write(bytes(3 << 20))
        except OSError: pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
try:
    download.download(f"http://127.0.0.1:{{server.server_port}}/big", {str(tmp_path / "big")!r})
except download.DownloadError as exc:
    print(len(asked), friendly.user_text(exc))
"""
    )
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=60, check=True
    )
    assert done.stdout.startswith("1 The game has a file that is too large for this drive.")


def test_a_read_limit_is_not_called_a_drive_problem():
    assert friendly.explain(OSError(errno.EFBIG, "larger than 10 bytes", "x")) == ""
    assert "FAT32" in friendly.explain(OSError(errno.EFBIG, os.strerror(errno.EFBIG)))


def test_a_paired_move_is_refused_with_the_error_its_window_shows(drive, tmp_path, monkeypatch):
    from nadare.core import pairedmove, relink

    game = tmp_path / "game"
    game.mkdir()
    with open(game / "big.pak", "wb") as handle:
        handle.truncate(2**32)
    monkeypatch.setattr(relocate, "_same_device", lambda a, b: False)
    target = drive("vfat") / "game"
    step = pairedmove.MoveStep("install", "install_dir", game, target, str(target), True, True)
    with pytest.raises(relink.RelinkError, match="FAT32"):
        pairedmove._check_space((step,))
