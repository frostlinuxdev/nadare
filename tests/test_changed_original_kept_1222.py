# SPDX-License-Identifier: GPL-3.0-or-later
"""#2668: an original that was written to after its copy was made is not deleted at start-up."""

from __future__ import annotations

import os
import shutil

import pytest

from nadare.core import folderproof, relocate


@pytest.fixture
def moved(tmp_path):
    """An original and its checked copy, as a Move leaves them before it deletes the first."""
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    for name in ("save", "system.reg"):
        (old / name).write_bytes(b"one")
        os.utime(old / name, (1000, 1000))
    shutil.copytree(old, new)
    assert folderproof.try_stamp(old, "original") is not None
    return old, new


def _mark_is_older(monkeypatch, old):
    """The mark was made a minute before anything this test writes."""
    made = os.lstat(old / folderproof.marker_name("original")).st_ctime_ns
    monkeypatch.setattr(relocate, "_marked_ns", lambda _old: made - 60 * 1_000_000_000)


def test_a_save_written_to_the_original_is_kept_when_the_game_also_saved(monkeypatch, moved):
    old, new = moved
    (old / "save").write_bytes(b"two")
    os.utime(old / "save", (2000, 2000))
    (new / "save").write_bytes(b"alt")
    os.utime(new / "save", (3000, 3000))
    _mark_is_older(monkeypatch, old)
    assert not relocate.remove_original(old, new, recheck=True).removed
    assert (old / "save").read_bytes() == b"two"


def test_an_untouched_original_goes_when_the_game_saved_since(moved):
    old, new = moved
    (new / "save").write_bytes(b"alt")
    os.utime(new / "save", (3000, 3000))
    assert relocate.remove_original(old, new, recheck=True).removed
    assert (new / "save").read_bytes() == b"alt"


def test_a_change_that_left_the_same_bytes_does_not_keep_the_original(monkeypatch, moved):
    old, new = moved
    _mark_is_older(monkeypatch, old)
    os.chmod(old / "save", 0o600)
    assert relocate.remove_original(old, new, recheck=True).removed


def test_the_mark_gives_the_time_of_the_copy(tmp_path, moved):
    old, _new = moved
    made = os.lstat(old / folderproof.marker_name("original")).st_ctime_ns
    assert relocate._marked_ns(old) == made
    assert relocate._marked_ns(tmp_path) is None
