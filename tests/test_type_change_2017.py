# SPDX-License-Identifier: GPL-3.0-or-later
"""A path that changes type between versions no longer wedges the update (#2017).

v1 ships the file ``data/x.bin``, v2 the folder ``data/x.bin/`` (or the reverse). The write
refused ("'x.bin' is not a folder") and the prune that would have removed v1's entry runs only
after every write, so Update and Repair failed for ever. An old entry the previous version
owned, unchanged, is now cleared first. Anything else in the way is still refused.
"""

from __future__ import annotations

import hashlib

import pytest
from _httpserver import Server

from nadare.core import directdl as dd

A = b"old file " * 10
B = b"new member " * 10


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


@pytest.fixture
def server():
    s = Server({"/a": A, "/b": B})
    yield s
    s.close()


def plan(s, version, *files):
    return dd.Plan(
        "T",
        version,
        files=tuple(dd.RemoteFile(p, s.url + u, len(d), md5=md5(d)) for p, u, d in files),
        prune_files=True,
    )


def test_a_file_that_becomes_a_folder(server, tmp_path):
    dd.sync(plan(server, "1", ("data/x.bin", "/a", A)), tmp_path)
    dd.sync(plan(server, "2", ("data/x.bin/inner", "/b", B)), tmp_path)
    assert (tmp_path / "data/x.bin/inner").read_bytes() == B
    dd.sync(plan(server, "2", ("data/x.bin/inner", "/b", B)), tmp_path)  # and stays done


def test_a_folder_that_becomes_a_file(server, tmp_path):
    dd.sync(plan(server, "1", ("data/x/one", "/a", A), ("data/x/deep/two", "/b", B)), tmp_path)
    dd.sync(plan(server, "2", ("data/x", "/b", B)), tmp_path)
    assert (tmp_path / "data/x").read_bytes() == B


def test_the_players_own_file_in_the_way_is_still_refused_and_kept(server, tmp_path):
    dd.sync(plan(server, "1", ("data/other", "/a", A)), tmp_path)
    (tmp_path / "data/x.bin").write_bytes(b"mine")
    with pytest.raises(dd.DirectError, match="not a folder"):
        dd.sync(plan(server, "2", ("data/x.bin/inner", "/b", B)), tmp_path)
    assert (tmp_path / "data/x.bin").read_bytes() == b"mine"


def test_an_old_file_the_player_changed_is_kept(server, tmp_path):
    dd.sync(plan(server, "1", ("data/x.bin", "/a", A)), tmp_path)
    (tmp_path / "data/x.bin").write_bytes(b"x" * len(A))  # same size, other bytes
    with pytest.raises(dd.DirectError, match="not a folder"):
        dd.sync(plan(server, "2", ("data/x.bin/inner", "/b", B)), tmp_path)
    assert (tmp_path / "data/x.bin").read_bytes() == b"x" * len(A)


def test_a_folder_holding_a_file_of_the_players_is_kept(server, tmp_path):
    dd.sync(plan(server, "1", ("data/x/one", "/a", A)), tmp_path)
    (tmp_path / "data/x/notes.txt").write_text("mine")
    with pytest.raises(dd.DirectError, match="folder is in the way"):
        dd.sync(plan(server, "2", ("data/x", "/b", B)), tmp_path)
    assert (tmp_path / "data/x/notes.txt").read_text() == "mine"
