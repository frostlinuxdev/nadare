# SPDX-License-Identifier: GPL-3.0-or-later
"""A drive that refuses ':' in file names cannot hold a Wine prefix (#2328 follow-up).

Proton makes ``dosdevices/c:`` while it creates a prefix. Drives mounted with Windows name rules
(NTFS through the desktop's automount, exFAT, network shares) allow symbolic links but refuse that
name, so Proton fails with "Invalid argument". The folder check tries such a name, and a prefix
build that fails this way says what to do instead of only "exit 1".
"""

from __future__ import annotations

import errno
import os

from nadare.core import fstype, runtimewatch


def _refuse_colons(monkeypatch):
    real = os.symlink

    def symlink(src, dst, *args, **kwargs):
        if ":" in os.path.basename(os.fspath(dst)):
            raise OSError(errno.EINVAL, "Invalid argument")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(fstype.os, "symlink", symlink)


def test_links_that_cannot_be_named_like_c_colon_do_not_count(tmp_path, monkeypatch):
    _refuse_colons(monkeypatch)
    assert fstype.links_work(tmp_path) is False
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".nadare-link-probe")]


def test_a_normal_folder_still_passes_and_is_left_clean(tmp_path):
    assert fstype.links_work(tmp_path) is True
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".nadare-link-probe")]


def test_such_a_drive_is_refused_as_a_prefix_place(tmp_path, monkeypatch):
    _refuse_colons(monkeypatch)
    monkeypatch.setattr(fstype, "fs_type", lambda path: "fuseblk")
    problem = fstype.prefix_problem(tmp_path)
    assert problem and str(tmp_path) in problem
    assert "c:" in problem


PROTON_LINES = [
    '  File "/x/proton", line 1034, in setup_prefix',
    '    os.symlink("../drive_c", self.prefix_dir + "/dosdevices/c:")',
    "OSError: [Errno 22] Invalid argument: '../drive_c' -> "
    "'/media/u/The/Nadare/Silver Palace/prefix/pfx//dosdevices/c:'",
]


def test_protons_refused_c_colon_link_is_explained():
    watch = runtimewatch.RuntimeWatch()
    for line in PROTON_LINES:
        watch.feed(line)
    text = watch.explain("prefix creation failed (exit 1)")
    assert text.startswith("prefix creation failed (exit 1)")
    assert "/media/u/The/Nadare/Silver Palace" in text
    assert "c:" in text
    assert "Move game" in text and "folder on a Linux drive" in text
    assert "Another folder" in text and "Change location" in text
    assert "NTFS" not in text  # the error identifies a refused name, not the format


def test_other_failures_get_no_such_hint():
    watch = runtimewatch.RuntimeWatch()
    watch.feed("OSError: [Errno 28] No space left on device: '/x/pfx/drive_c/a'")
    assert watch.explain("prefix creation failed (exit 1)") == "prefix creation failed (exit 1)"
