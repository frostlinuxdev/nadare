# SPDX-License-Identifier: GPL-3.0-or-later
"""Silver Palace patches itself; Nadare leaves the files it replaced to the game (#2405).

At its first start the game moves its own ``Saved/Version/Version.txt`` past the version of
Nadare's file list (1.0.0.0 to 1.0.0.17, measured 12-12) and deletes list files under
``Saved/PersistentDownloadDir/Paks`` that its new packs replace (889 files, 11.16 GB). Until
this change Repair, Update and Check game files saw those as missing and fetched them again,
and wrote ``Version.txt`` back, so the game patched again at its next start. Play named them
as missing too and pointed at Check game files.

Once the game's version is past the one Nadare installed: a missing list file under the
game's pack folder is the game's business, and ``Version.txt`` is the game's own while its
version is not older than the list's. Files that are present are still checked as before,
and nothing outside the pack folder changes.
"""

from __future__ import annotations

import json

import pytest
from _backend_helpers import make_context
from test_directdl_prune import md5, server  # noqa: F401 - fixture reuse

from nadare.core import backends, installedfiles
from nadare.core import directdl as dd
from nadare.core.events import Event
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"
PAKS = sp.GAME_PACKS_DIR
VERSION = sp.GAME_VERSION_FILE
GONE = PAKS + "BaseSpecial-1.0.0.1-Base1-002/pakchunk1-BaseExtern-Windows.pak"
KEPT = PAKS + "Normal-1.0.0.1-001/pakchunk2-Windows.pak"
EXE = "SilverPalace/Binaries/Win64/SilverPalaceClient-Win64-Shipping.exe"


def _rf(path: str, data: bytes = b"x") -> dd.RemoteFile:
    return dd.RemoteFile(path, "https://example.invalid/" + path, len(data), md5=md5(data))


def _list_plan(version: str = "1.0.0.0") -> dd.Plan:
    return dd.Plan(
        "SilverPalace",
        version,
        files=(_rf(GONE), _rf(KEPT), _rf(VERSION), _rf(EXE)),
        prune_files=True,
    )


def _install(root, game_version: str | None, *, gone: bool = True) -> None:
    for path in (KEPT, EXE) if gone else (GONE, KEPT, EXE):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(b"x")
    if game_version is not None:
        (root / VERSION).parent.mkdir(parents=True, exist_ok=True)
        (root / VERSION).write_text(game_version)  # the game writes no newline


# ---- the plan --------------------------------------------------------------------------


def test_a_patched_game_keeps_its_deletions_and_its_version_file(tmp_path):
    _install(tmp_path, "1.0.0.17")
    plan = sp.leave_to_game(_list_plan(), tmp_path, recorded="1.0.0.0")
    assert [rf.path for rf in plan.files] == [KEPT, EXE]
    assert plan.keep_paths == frozenset({GONE, VERSION})


def test_a_game_that_has_not_patched_gets_the_whole_list(tmp_path):
    _install(tmp_path, "1.0.0.0")
    plan = sp.leave_to_game(_list_plan(), tmp_path, recorded="1.0.0.0")
    assert plan == _list_plan()
    assert plan.keep_paths == frozenset()


def test_no_version_file_means_nothing_is_left_out(tmp_path):
    _install(tmp_path, None)
    assert sp.leave_to_game(_list_plan(), tmp_path, recorded="1.0.0.0") == _list_plan()


@pytest.mark.parametrize("text", ["", "garbage", "1.0.0.17\x00", "../1.0.0.17"])
def test_an_unreadable_version_file_means_nothing_is_left_out(tmp_path, text):
    _install(tmp_path, text)
    assert sp.leave_to_game(_list_plan(), tmp_path, recorded="1.0.0.0").keep_paths == frozenset()


def test_a_trailing_newline_still_reads(tmp_path):
    _install(tmp_path, "1.0.0.17\n")
    assert VERSION in sp.leave_to_game(_list_plan(), tmp_path, recorded="1.0.0.0").keep_paths


def test_a_missing_file_outside_the_pack_folder_is_still_fetched(tmp_path):
    _install(tmp_path, "1.0.0.17")
    (tmp_path / EXE).unlink()
    plan = sp.leave_to_game(_list_plan(), tmp_path, recorded="1.0.0.0")
    assert EXE in [rf.path for rf in plan.files]


def test_a_newer_list_than_the_game_writes_its_version_file(tmp_path):
    """The list moved past the game's own patch: its version file is the newer one."""
    _install(tmp_path, "1.0.0.17")
    plan = sp.leave_to_game(_list_plan("1.0.0.20"), tmp_path, recorded="1.0.0.0")
    assert VERSION in [rf.path for rf in plan.files]
    assert plan.keep_paths == frozenset({GONE})


def test_without_a_record_the_list_version_is_the_baseline(tmp_path):
    _install(tmp_path, "1.0.0.17")
    plan = sp.leave_to_game(_list_plan(), tmp_path, recorded=None)
    assert plan.keep_paths == frozenset({GONE, VERSION})


# ---- the sync: what the plan keeps is never pruned --------------------------------------


def test_a_kept_path_survives_the_prune_of_a_later_sync(server, tmp_path):  # noqa: F811
    blobs = {VERSION: b"1.0.0.0", KEPT: b"pack", EXE: b"MZ"}
    srv = server({"/" + name: blob for name, blob in blobs.items()})

    def plan(names, keep=frozenset()):
        files = tuple(
            dd.RemoteFile(n, srv.url + "/" + n, len(blobs[n]), md5=md5(blobs[n])) for n in names
        )
        return dd.Plan("SilverPalace", "1.0.0.0", files=files, prune_files=True, keep_paths=keep)

    dd.sync(plan(blobs), tmp_path)
    # Unchanged since the list installed it, which is when the prune would remove it: a
    # file the game rewrote is already safe, as the prune only removes untouched files.
    dd.sync(plan([KEPT, EXE], keep=frozenset({VERSION})), tmp_path)
    assert (tmp_path / VERSION).read_bytes() == b"1.0.0.0"
    # The ledger now leaves it out, so a later sync has nothing to prune either.
    dd.sync(plan([KEPT, EXE]), tmp_path)
    assert (tmp_path / VERSION).read_bytes() == b"1.0.0.0"


# ---- the backend ----------------------------------------------------------------------


def _backend(tmp_path, game_version, recorded="1.0.0.0"):
    values = {"prefix": str(tmp_path / "prefix"), "install_dir": str(tmp_path / "game")}
    ctx = make_context(tmp_path, KIND, values)
    events: list[Event] = []
    ctx.emit = events.append
    b = backends.get(KIND)(ctx)
    root = b.install_dir()
    root.mkdir(parents=True)
    _install(root, game_version)
    record = installedfiles.record_path(root)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "game": b._installed_tag(),
                "version": recorded,
                "files": {p: {"size": 1, "md5": md5(b"x")} for p in (GONE, KEPT, VERSION, EXE)},
            }
        )
    )
    b._read_version_file = lambda: {"version": recorded}  # type: ignore[method-assign]
    return b, events


def test_the_backend_plan_leaves_the_patched_files_to_the_game(tmp_path, monkeypatch):
    b, _ = _backend(tmp_path, "1.0.0.17")
    monkeypatch.setattr(type(b), "plan_factory", staticmethod(lambda fetch, **kw: _list_plan()))
    plan = b.plan()
    assert [rf.path for rf in plan.files] == [KEPT, EXE]
    assert plan.keep_paths == frozenset({GONE, VERSION})


def test_play_does_not_call_the_games_own_deletions_missing(tmp_path):
    b, events = _backend(tmp_path, "1.0.0.17")
    assert b._note_missing_files() == []
    assert not [e for e in events if e.kind == "status"]


def test_play_still_names_a_missing_file_the_game_did_not_remove(tmp_path):
    b, events = _backend(tmp_path, "1.0.0.17")
    (b.install_dir() / EXE).unlink()
    assert b._note_missing_files() == [EXE]


def test_before_the_game_patches_a_missing_pack_is_still_named(tmp_path):
    b, _ = _backend(tmp_path, "1.0.0.0")
    assert b._note_missing_files() == [GONE]


def test_interrupted_patch_notice_only_for_packs(tmp_path):
    b, events = _backend(tmp_path, "1.0.0.0")
    b._note_missing_files()
    message = next(e.message for e in events if e.kind == "status")
    assert "interrupted" in message and "Play" in message
    assert "Check game files" not in message
    events.clear()
    (b.install_dir() / EXE).unlink()
    b._note_missing_files()
    assert any("Check game files" in e.message for e in events if e.kind == "status")
