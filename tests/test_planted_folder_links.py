# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Folders a game can replace with a link: Nadare neither writes nor deletes through them.

#2732 (NIKKE's downloader folder), #2733 (the game patches' state folder).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_nikke_silent import _backend, rig  # noqa: F401  (rig is a fixture)
from test_patches import AFTER, BEFORE, make_archive, make_install, make_spec

from nadare.core import patches


def _listing(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): path.read_text() if path.is_file() else "<dir>"
        for path in sorted(folder.rglob("*"))
    }


@pytest.mark.parametrize(
    "linked",
    [
        "drive_c",
        "drive_c/users/steamuser/AppData",
        "drive_c/users/steamuser/AppData/Local",
    ],
)
def test_the_nikke_downloader_is_not_unpacked_through_a_link(tmp_path, rig, linked):  # noqa: F811
    calls, _state, installer = rig
    wanted = "drive_c/users/steamuser/AppData/Local/nikkeminiloader"
    outside = tmp_path / "outside"
    precious = outside / Path(wanted).relative_to(linked) / "mine.txt"
    precious.parent.mkdir(parents=True)
    precious.write_text("keep")
    link = tmp_path / "prefix" / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)

    _backend(tmp_path).install()

    assert precious.read_text() == "keep"
    assert [p.name for p in precious.parent.iterdir()] == ["mine.txt"]
    # The installer's own window is the way instead; it runs inside Wine.
    assert len(calls) == 1 and str(installer) in calls[0]


@pytest.mark.parametrize("linked", [".nadare-patches", ".nadare-patches/backups"])
def test_a_patch_is_not_applied_through_a_linked_state_folder(tmp_path, linked):
    root = make_install(tmp_path)
    archive = make_archive(tmp_path, {"table_data.bytes": AFTER})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mine.txt").write_text("keep")
    link = root / linked
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(patches.PatchError, match="link"):
        patches.apply(root, make_spec(archive), archive)

    assert _listing(outside) == {"mine.txt": "keep"}
    assert (root / "Data/table.r").read_bytes() == BEFORE


def test_reverting_does_not_delete_through_a_linked_backup_folder(tmp_path):
    root = make_install(tmp_path)
    archive = make_archive(tmp_path, {"table_data.bytes": AFTER})
    spec = make_spec(archive)
    patches.apply(root, spec, archive)
    outside = tmp_path / "outside"
    (outside / spec.id).mkdir(parents=True)
    (outside / spec.id / "mine.txt").write_text("keep")
    backups = root / ".nadare-patches/backups"
    backups.rename(root / ".nadare-patches/old")
    backups.symlink_to(outside, target_is_directory=True)
    (root / "Data/table.r").write_bytes(b"rewritten by the game")  # nothing left to put back

    with pytest.raises(patches.PatchError, match="link"):
        patches.revert(root, spec.id, keep_backups=False)

    assert (outside / spec.id / "mine.txt").read_text() == "keep"
