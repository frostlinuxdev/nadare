# SPDX-License-Identifier: GPL-3.0-or-later
"""A hand-edited settings file with a wrong value in it never breaks a check in the window."""

from __future__ import annotations

import threading

import pytest

from nadare.core import fstype
from nadare.gui.main_window_parts.cleanup import CleanupMixin


class _Config:
    notice = ""
    profiles = {"box": {}}

    def __init__(self, seen):
        self.data = {"sandbox_broad_seen": seen, "flatpak_reach_seen": seen}

    def profiles_copy(self):
        return dict(self.profiles)


@pytest.mark.parametrize("seen", [5, True, "abc", {"a": 1}, None])
@pytest.mark.parametrize("check", ["sandbox_broad", "flatpak_reach"])
def test_a_seen_list_that_is_not_a_list_counts_as_empty(seen, check):
    got = []

    class Window(CleanupMixin):
        def _run_sandbox_broad_check(self, profiles, seen):
            got.append(seen)

        _run_flatpak_reach_check = _run_sandbox_broad_check

    window = Window()
    window.config = _Config(seen)
    getattr(window, f"_start_{check}_check")()
    for thread in threading.enumerate():
        if thread.name in ("sandbox-folders", "flatpak-folders"):
            thread.join(5)
    assert got == [[]]


def test_a_path_with_a_nul_is_on_no_file_system():
    assert fstype.fs_type("/tmp/a\0b") is None
    assert fstype.is_ntfs("/tmp/a\0b") is False
