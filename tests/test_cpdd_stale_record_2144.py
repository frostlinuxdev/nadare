# SPDX-License-Identifier: GPL-3.0-or-later
"""Closing CPDD without changes over a record whose files a game update removed (#2144).

A game update can delete or rename files CPDD once changed. The record still lists them; a file
that is gone is not Japanese text coming back, so it must not make Nadare tell the player to
apply again when CPDD itself has nothing to apply.
"""

from __future__ import annotations

import hashlib

import pytest
from test_externalops import REL, TOOL, FakeBackend, _run
from test_externalops import _fakes as _fakes_for

from nadare.core import externalops, externalpatch
from nadare.core.backends import BackendError

GONE = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/gone.r"
OTHER = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/b.r"


@pytest.fixture
def backend(tmp_path):
    root = tmp_path / "game"
    d = root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles"
    d.mkdir(parents=True)
    (d / "a.r").write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2", "game_tag": "AZUPRO_JP"}')
    return FakeBackend(root)


def _with_a_file_the_update_removed(backend, tmp_path):
    first = _run(backend, tmp_path)
    files = dict(first.files)
    files[GONE] = hashlib.sha256(b"english gone").hexdigest()
    (backend.root / OTHER).write_bytes(b"english b")
    files[OTHER] = hashlib.sha256(b"english b").hexdigest()
    externalpatch.save_record(backend.root, externalpatch.dataclasses.replace(first, files=files))
    backend.edits = False
    backend.ctx.events.clear()


def test_files_an_update_removed_do_not_read_as_japanese_back(backend, tmp_path):
    _with_a_file_the_update_removed(backend, tmp_path)
    record = _run(backend, tmp_path)
    done = [e.message for e in backend.ctx.events if e.kind == "done"]
    assert done == [
        "CPDD closed without changes: the translation is still in place. "
        "Press Launch in Nadare to play."
    ]
    assert record is not None and GONE not in record.files and REL in record.files


def test_the_record_forgets_the_removed_files(backend, tmp_path):
    _with_a_file_the_update_removed(backend, tmp_path)
    _run(backend, tmp_path)
    kept = externalpatch.load_record(backend.root, TOOL.id)
    assert kept is not None and set(kept.files) == {REL, OTHER}
    assert externalpatch.state(backend.root, kept) == "applied"


def test_a_file_back_to_other_bytes_still_says_to_apply_again(backend, tmp_path):
    _with_a_file_the_update_removed(backend, tmp_path)
    (backend.root / OTHER).write_bytes(b"japanese again")
    with pytest.raises(BackendError, match="a game update put some Japanese text back"):
        _run(backend, tmp_path)
    assert set(externalpatch.load_record(backend.root, TOOL.id).files) == {REL, OTHER}


MARKER = TOOL.marker


def _with_a_file_the_update_rewrote(backend, tmp_path):
    first = _run(backend, tmp_path)
    files = dict(first.files)
    (backend.root / MARKER).write_bytes(b"english marker")
    files[MARKER] = hashlib.sha256(b"english marker").hexdigest()
    (backend.root / OTHER).write_bytes(b"rewritten by the game update")
    files[OTHER] = hashlib.sha256(b"english b").hexdigest()
    externalpatch.save_record(backend.root, externalpatch.dataclasses.replace(first, files=files))
    backend.edits = False
    backend.ctx.events.clear()


def test_with_the_marker_still_patched_cpdd_is_trusted(backend, tmp_path):
    """CPDD applied nothing: the rewritten file is not one it patches any more, and telling
    the player to apply again would loop."""
    _with_a_file_the_update_rewrote(backend, tmp_path)
    record = _run(backend, tmp_path)
    done = [e.message for e in backend.ctx.events if e.kind == "done"]
    assert done and done[-1].startswith("CPDD closed without changes: the translation is still")
    # The rewritten file stays on record with its bytes now: a later undo or switch must still
    # put it back, or the next patcher finds text it does not know.
    assert record is not None and set(record.files) == {REL, MARKER, OTHER}
    kept = externalpatch.load_record(backend.root, TOOL.id)
    assert kept.files[OTHER] == hashlib.sha256(b"rewritten by the game update").hexdigest()
    assert externalpatch.state(backend.root, kept) == "applied"


def test_a_marker_back_to_other_bytes_still_says_to_apply_again(backend, tmp_path):
    _with_a_file_the_update_rewrote(backend, tmp_path)
    (backend.root / MARKER).write_bytes(b"japanese marker from an update")
    with pytest.raises(BackendError, match="a game update put some Japanese text back"):
        _run(backend, tmp_path)


def test_an_undo_closed_unchanged_never_rewrites_the_record(backend, tmp_path):
    """Opened only to restore Japanese before another patcher and closed unchanged: the files
    that differ are not taken as CPDD's text, and the switch stops."""
    _with_a_file_the_update_rewrote(backend, tmp_path)
    before = externalpatch.load_record(backend.root, TOOL.id)
    release, exe, _ = _fakes_for(tmp_path)
    with pytest.raises(BackendError):
        externalops._run_windowed(
            backend, TOOL, backend.root, lambda t: release, lambda *a, **k: exe,
            then=externalpatch.TORIKUSHIII_EN,
        )
    assert externalpatch.load_record(backend.root, TOOL.id).files == before.files


def test_a_record_whose_files_are_all_gone_is_kept_whole(backend, tmp_path):
    """With every recorded file gone there is nothing left to compare: the record stays as it is."""
    record = _run(backend, tmp_path)
    assert record is not None and record.files
    for rel in record.files:
        (backend.root / rel).unlink(missing_ok=True)
    assert externalpatch.forget_missing(backend.root, record).files == record.files
    kept = externalpatch.load_record(backend.root, TOOL.id)
    assert kept is not None and kept.files == record.files
