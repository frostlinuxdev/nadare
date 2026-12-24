# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A damaged patch record is always reported as a patch error, whatever the damage."""

from __future__ import annotations

import json

import pytest

from nadare.core import patches

DAMAGE = {
    "not text": b"\xff\xfe\x00\x01",
    "bad path": json.dumps(
        {"version": 1, "patches": {"a": {"files": [{"dest": "../x"}]}}}
    ).encode(),
    "bad hash": json.dumps(
        {"version": 1, "patches": {"a": {"files": [{"dest": "x", "member": "x"}]}}}
    ).encode(),
    "nested": b"[" * 200_000,
    "empty": b"",
}


@pytest.fixture(params=DAMAGE.values(), ids=list(DAMAGE))
def damaged(request, tmp_path):
    folder = tmp_path / patches.STATE_DIR_NAME
    folder.mkdir()
    return tmp_path, folder, request.param


def test_a_damaged_state_file_is_a_patch_error(damaged):
    root, folder, data = damaged
    (folder / patches.STATE_NAME).write_bytes(data)
    with pytest.raises(patches.PatchError):
        patches.applied_patches(root)
    with pytest.raises(patches.PatchError):
        patches.revert(root, "a")
    assert (folder / patches.STATE_NAME).read_bytes() == data


def test_a_damaged_journal_is_a_patch_error(damaged):
    root, folder, data = damaged
    (folder / patches.JOURNAL_NAME).write_bytes(data)
    with pytest.raises(patches.PatchError):
        patches.recover(root)
    assert (folder / patches.JOURNAL_NAME).read_bytes() == data
