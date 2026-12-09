# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Endfield patch's space check counts the files it writes, not only its download (#2371).

The patch writes every new file beside the old ones and removes the old ones only at the end,
so the disk must hold the download and all the new files at once. A check that counted only
the download let an update fill the disk halfway through.
"""

from __future__ import annotations

import dataclasses

import pytest
from test_endfield_delta_1936 import BASE, DIFF, DIFF2, WHOLE, Setup

from nadare.core import endfieldpatch


def _writes(s: Setup) -> int:
    # The two diffed files, the whole file, and room for the largest diff while it is unpacked.
    diff = max(int(f["patch"][0]["patch_size"]) for f in s.files if f.get("patch"))
    return 2 * len(s.new) + len(s.whole) + diff


def _need(s: Setup) -> int:
    # The download (package_size) plus the new files, here larger than the publisher's total.
    s.info = dataclasses.replace(s.info, total_size=s.info.package_size)
    return s.info.package_size + _writes(s) + endfieldpatch.SPARE_BYTES


def test_room_for_the_download_but_not_the_new_files_writes_nothing(tmp_path):
    s = Setup(tmp_path)
    s.free = _need(s) - 1
    with pytest.raises(endfieldpatch.PatchUnavailable, match="free space") as caught:
        s.apply()
    assert s.downloads == []  # refused before any byte
    assert not (s.root / DIFF).exists()
    assert not (s.root / WHOLE).exists()
    assert (s.root / BASE).read_bytes() == s.old  # the installed game is untouched
    assert str(_need(s)) in str(caught.value)


def test_room_for_the_download_and_the_new_files_patches(tmp_path):
    s = Setup(tmp_path)
    s.free = _need(s)
    outcome = s.apply()
    assert outcome.patched == 2
    assert outcome.whole == 1


def test_a_file_already_written_is_not_counted_again(tmp_path):
    s = Setup(tmp_path)
    s.apply()  # everything written once
    for name in (DIFF, DIFF2, WHOLE):
        assert (s.root / name).exists()
    s.free = s.info.total_size + endfieldpatch.SPARE_BYTES  # room for the download only
    outcome = s.apply()
    assert outcome.already == 3


def test_a_file_the_patch_leaves_to_the_full_download_is_not_counted(tmp_path):
    s = Setup(tmp_path)
    # TYPE2 and ODD are left to the full sync; SAME has nothing to write.
    s.free = _need(s)
    assert s.apply().patched == 2


def test_a_publisher_total_larger_than_the_count_still_rules(tmp_path):
    s = Setup(tmp_path)
    s.info = dataclasses.replace(s.info, total_size=s.info.package_size + _writes(s) + 10**6)
    s.free = s.info.total_size + endfieldpatch.SPARE_BYTES - 1
    with pytest.raises(endfieldpatch.PatchUnavailable, match="free space"):
        s.apply()
    assert s.downloads == []
