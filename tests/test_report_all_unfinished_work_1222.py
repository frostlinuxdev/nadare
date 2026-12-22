# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The report's list of unfinished work knows the paired move and the prefix rebuild too."""

from __future__ import annotations

import pytest

from nadare.core import pairedmove, pending, prefixmove, relocate, removal


def test_the_list_uses_the_keys_of_the_code_that_writes_them():
    assert pending.PAIRED == pairedmove.JOURNAL_KEY
    assert pending.REBUILD == prefixmove.REBUILD_KEY
    assert pending.IN_PROGRESS == relocate.MOVE_IN_PROGRESS
    assert pending.ORIGINALS == relocate.PENDING_ORIGINALS
    assert pending.REMOVAL == removal._PENDING_REMOVAL


def test_a_cut_off_rebuild_and_paired_move_are_described(tmp_path):
    old = tmp_path / "prefix.bak"
    old.mkdir()
    found = pending.unfinished({
        "nikke": {pending.REBUILD: {"prefix": str(tmp_path / "prefix"), "backup": str(old)}},
        "pgr": {pending.PAIRED: {"phase": "prepared", "steps": [
            {"source": str(old), "destination": str(tmp_path / "there")}]}},
    })
    rebuild, paired = found
    assert (rebuild.profile, rebuild.kind) == ("nikke", "rebuild")
    assert "prefix (gone)" in rebuild.detail and "prefix.bak (still there)" in rebuild.detail
    assert (paired.profile, paired.kind) == ("pgr", "paired-move")
    assert "prefix.bak (still there)" in paired.detail and "there (gone)" in paired.detail
    assert all(entry.kind in pending.LABELS for entry in found)


@pytest.mark.parametrize("record", ["text", {}, [], {"steps": [1]}, {"steps": 3}, {"backup": 5}])
@pytest.mark.parametrize("key", [pending.PAIRED, pending.REBUILD])
def test_a_damaged_record_is_named_and_never_raises(key, record):
    (entry,) = pending.unfinished({"pgr": {key: record}})
    assert entry.detail == "damaged record"
