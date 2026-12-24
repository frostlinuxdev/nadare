# SPDX-License-Identifier: GPL-3.0-or-later
"""Clearing the copy of a stopped Move can itself be stopped, and goes on later (#2674)."""

from __future__ import annotations

import os

import pytest

from nadare.core import folderproof, relocate


class Killed(BaseException):
    pass


def _stopped_move(tmp_path):
    src, dst = tmp_path / "a" / "prefix", tmp_path / "b" / "prefix"
    src.mkdir(parents=True)
    dst.parent.mkdir()
    (src / "system.reg").write_text("reg", encoding="utf-8")
    profile: dict = {"prefix": str(src)}
    relocate.begin_move(profile, src, dst)
    partial = dst.with_name(dst.name + relocate.PARTIAL_SUFFIX)
    partial.mkdir()
    relocate.record_partial(profile[relocate.MOVE_IN_PROGRESS], partial)
    for name in ("one", "two", "three"):
        (partial / name).mkdir()
        (partial / name / "file").write_text("half", encoding="utf-8")
    return profile, src, partial


def test_a_clean_up_that_is_killed_goes_on_at_the_next_start(tmp_path, monkeypatch):
    profile, src, partial = _stopped_move(tmp_path)
    left = [3]

    def dying(real):
        def call(*args, **kwargs):
            if not left[0]:
                raise Killed
            left[0] -= 1
            return real(*args, **kwargs)

        return call

    with monkeypatch.context() as m:
        m.setattr(os, "unlink", dying(os.unlink))
        m.setattr(os, "rmdir", dying(os.rmdir))
        with pytest.raises(Killed):
            relocate.finish_interrupted_moves({"g": profile})
    assert partial.is_dir()
    assert folderproof.read_token(partial, "move")

    notes = relocate.finish_interrupted_moves({"g": profile})

    assert not partial.exists(), notes
    assert relocate.MOVE_IN_PROGRESS not in profile
    assert (src / "system.reg").read_text(encoding="utf-8") == "reg"


def test_a_copy_that_cannot_be_cleared_keeps_its_record(tmp_path, monkeypatch):
    profile, _src, partial = _stopped_move(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(relocate, "discard_copy", lambda *a: False)
        notes = relocate.finish_interrupted_moves({"g": profile})
    assert any("could not remove" in note for note in notes)
    assert relocate.MOVE_IN_PROGRESS in profile
    relocate.finish_interrupted_moves({"g": profile})
    assert not partial.exists()


def test_a_read_only_folder_in_a_copy_is_cleared(tmp_path):
    copy = tmp_path / "copy"
    (copy / "locked" / "inner").mkdir(parents=True)
    (copy / "locked" / "inner" / "file").write_text("x", encoding="utf-8")
    mark = folderproof.stamp(copy, "move")
    proof = folderproof.record_of([mark.dev, mark.ino], mark.token)
    os.chmod(copy / "locked" / "inner", 0o555)
    os.chmod(copy / "locked", 0o555)
    os.chmod(copy, 0o555)
    assert relocate.discard_copy(copy, "move", proof)
    assert not copy.exists()


def test_a_cancelled_copy_goes_with_its_marker_last(tmp_path, monkeypatch):
    src, dst = tmp_path / "a" / "prefix", tmp_path / "b" / "prefix"
    src.mkdir(parents=True)
    dst.parent.mkdir()
    (src / "system.reg").write_text("reg", encoding="utf-8")
    profile: dict = {"prefix": str(src)}
    relocate.begin_move(profile, src, dst)
    monkeypatch.setattr(relocate, "_same_device", lambda a, b: False)

    def cancelled(_src, partial, *_a):
        (partial / "half").write_text("half", encoding="utf-8")
        raise relocate.RelocateError("cancelled")

    monkeypatch.setattr(relocate, "_copy", cancelled)
    monkeypatch.setattr(
        relocate, "_remove_partial", lambda p: pytest.fail("the marker would not go last")
    )
    with pytest.raises(relocate.RelocateError, match="cancelled"):
        relocate.move_tree(src, dst, journal=profile[relocate.MOVE_IN_PROGRESS])
    assert os.listdir(dst.parent) == []
