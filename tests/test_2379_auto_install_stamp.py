# SPDX-License-Identifier: GPL-3.0-or-later
"""#2379: the automatic 32-bit install runs once per set of missing packages, not once per start.

``flatpak install`` exits 0 for packages that are already installed. When the check still
reports them missing (a check bug, a host oddity), every start would install nothing and
restart. A stamp in the state folder records the packages the automatic install handled;
the same set is not installed or restarted for again, a different set is.
"""

from __future__ import annotations

from nadare.core import flatpakgl, paths

REFS = ("org.freedesktop.Platform.Compat.i386//26.08",)


def test_the_stamp_records_the_handled_packages():
    assert not flatpakgl.auto_install_done(REFS)
    flatpakgl.remember_auto_install(REFS)
    assert flatpakgl.auto_install_done(REFS)
    assert flatpakgl.auto_install_done(tuple(reversed(REFS)))
    assert not flatpakgl.auto_install_done((*REFS, "org.freedesktop.Platform.GL32.default//26.08"))
    assert flatpakgl.auto_stamp_path().parent == paths.state_dir()


def test_an_unreadable_stamp_counts_as_not_done(tmp_path):
    flatpakgl.auto_stamp_path().parent.mkdir(parents=True, exist_ok=True)
    flatpakgl.auto_stamp_path().write_bytes(b"\xff\xfe\x00")
    assert not flatpakgl.auto_install_done(REFS)
