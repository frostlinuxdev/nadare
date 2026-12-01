# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2039: a recorded patch with some files still patched reads ``partial``, not ``undone``.

Seen 11-30 on a real Azur install: a game update rewrote 1 of 3 KiboTL files and moved the build;
``patch status`` said ``undone`` while ``external-run`` refused CPDD because files were still in
place. Status and the run's guard must agree, and both must name the way out (turn it off).
"""

from __future__ import annotations

import dataclasses

import pytest
from test_patch_game_build import NEW, OLD  # noqa: F401
from test_patch_update import (  # noqa: F401 - fixtures
    KIND,
    PATCH_ID,
    UPLOAD_V1,
    _make_two_file_spec,
    env,
)

from nadare import app
from nadare.core import backends, externalops, patches, patchops, patchspecs
from nadare.core.config import Config

ORIG2 = b"original second file\n" * 30
AFTER2 = b"english second file\n" * 32


@pytest.fixture
def two(env, monkeypatch):  # noqa: F811
    """A two-file patch applied on build OLD; the test may move the build or rewrite files."""
    build = {"now": OLD}
    monkeypatch.setitem(patchspecs.BUILD_PROBES, KIND, lambda root: build["now"])
    root, tmp_path = env["root"], env["tmp_path"]
    (root / "Data/second.r").write_bytes(ORIG2)
    spec, archive = _make_two_file_spec(tmp_path, "two.zip", UPLOAD_V1, AFTER2, ORIG2)
    spec = dataclasses.replace(spec, game_build=OLD)
    env["zips"][spec.archive_sha256] = archive
    env["current"]["spec"] = spec
    patchops.apply(env["backend"], PATCH_ID)
    env["spec"] = spec
    env["build"] = build
    return env


def test_some_files_still_patched_after_the_build_moved_is_partial(two):
    (two["root"] / "Data/second.r").write_bytes(ORIG2)  # the update rewrote one file
    two["build"]["now"] = NEW
    assert patchops.state(two["backend"], PATCH_ID) == "partial"


def test_all_files_still_patched_after_the_build_moved_is_partial(two):
    # The game moved on but left every patched file: still in place, so not "undone".
    two["build"]["now"] = NEW
    assert patchops.state(two["backend"], PATCH_ID) == "partial"


def test_no_file_still_patched_after_the_build_moved_is_undone(two):
    root = two["root"]
    (root / "Data/second.r").write_bytes(ORIG2)
    (root / "Data/table.r").write_bytes(b"rewritten by the update\n" * 9)
    two["build"]["now"] = NEW
    assert patchops.state(two["backend"], PATCH_ID) == "undone"


def test_some_files_still_patched_on_the_same_build_is_partial(two):
    (two["root"] / "Data/second.r").write_bytes(ORIG2)
    assert patchops.state(two["backend"], PATCH_ID) == "partial"


def test_still_applied_on_the_same_build(two):
    assert patchops.state(two["backend"], PATCH_ID) == "applied"


def test_status_and_the_external_guard_agree(two):
    """Whenever external-run would refuse, status must not read ``undone``."""
    root = two["root"]
    (root / "Data/second.r").write_bytes(ORIG2)
    two["build"]["now"] = NEW
    record = patches.applied_patches(root)[0]
    assert patches.in_place(root, record)
    assert patchops.state(two["backend"], PATCH_ID) != "undone"


def test_cli_status_for_partial_says_to_turn_it_off(two, tmp_path, monkeypatch, capsys):
    (two["root"] / "Data/second.r").write_bytes(ORIG2)
    two["build"]["now"] = NEW
    cfg_path = tmp_path / "config.json"
    config = Config.load(cfg_path)
    config.add_profile("azur", backend="wine", title="Azur")
    config.save()
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: two["backend"])
    assert app.run_cli(["-c", str(cfg_path), "patch", "status", "-p", "azur"]) == 0
    out = capsys.readouterr().out
    assert "partial" in out and "undone" not in out
    assert f"patch remove --id {PATCH_ID}" in out


def test_page_note_for_a_recorded_patch_says_to_turn_it_off(two, monkeypatch):
    two["build"]["now"] = NEW
    monkeypatch.setattr(
        patches, "_hash_file", lambda *a, **k: pytest.fail("the page note must not hash")
    )
    note = patchops.page_note(two["backend"], two["spec"])
    assert OLD in note and NEW in note
    assert "turn" in note.lower() and "off" in note.lower()


def test_page_note_without_a_record_keeps_the_wait_wording(two):
    patchops.remove(two["backend"], PATCH_ID)
    two["build"]["now"] = NEW
    note = patchops.page_note(two["backend"], two["spec"])
    assert OLD in note and NEW in note
    assert "turn it off" not in note.lower()


def test_external_run_takes_a_partial_overlay_out_first(two, monkeypatch):
    """#2054: KiboTL is retired; a patcher run takes it out instead of refusing.

    Only the file still patched is put back; the one the update rewrote stays as it is.
    """
    from test_patch_update import ORIGINAL

    from nadare.core import externalpatch

    root = two["root"]
    (root / "Data/second.r").write_bytes(ORIG2)  # the update rewrote one file
    two["build"]["now"] = NEW

    from nadare.core import patchspecs

    def stop_here(*a, **k):
        raise externalpatch.ExternalToolError("stop here")

    monkeypatch.setattr(patchspecs, "RETIRED", {"test-en": "retired"})
    monkeypatch.setattr(externalops, "_tool", lambda backend, tool_id: externalpatch.CPDD_EN)
    monkeypatch.setattr(externalpatch, "write_launcher_config", lambda tool, root: None)
    monkeypatch.setattr(externalops, "_link_into_prefix", lambda *a: None)
    exe = root.parent / "patcher.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(externalops, "_get_exe", lambda *a, **k: ("patcher-v1", exe, False))
    monkeypatch.setattr(externalpatch, "run_tool", stop_here)  # the overlay is out by now
    with pytest.raises(backends.BackendError, match="stop here"):
        externalops.run(two["backend"], "cpdd-en", consent=True)
    assert patches.applied_patches(root) == ()
    assert (root / "Data/table.r").read_bytes() == ORIGINAL
    assert (root / "Data/second.r").read_bytes() == ORIG2
