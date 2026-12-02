# SPDX-License-Identifier: GPL-3.0-or-later
"""A recycled PID must not keep a stale staging folder forever (audit 11-30, P09 F7).

A lease marker written with a held ``flock`` ("<pid> lease") proves its owner by the lock,
in any PID namespace. The PID was checked first, so after a reboot any unrelated process with
that PID kept the dead run's ``.unpack-*`` tree (up to 1.6 GB) forever.
"""

from __future__ import annotations

import os

from nadare.core import ownerlease


def _stale(tmp_path, text):
    folder = tmp_path / ".unpack-x"
    folder.mkdir()
    (folder / ownerlease.MARKER).write_text(text)
    return folder


def test_a_let_go_lease_whose_pid_was_reused_may_go(tmp_path):
    folder = _stale(tmp_path, f"{os.getpid()} lease\n")  # a live PID, but nobody holds the lock
    assert ownerlease.may_remove(folder, unknown_min_age=10**9)


def test_a_held_lease_is_kept(tmp_path):
    folder = tmp_path / ".unpack-y"
    folder.mkdir()
    lease = ownerlease.take(folder)
    try:
        assert not ownerlease.may_remove(folder, unknown_min_age=0)
    finally:
        lease.release()


def test_a_bare_pid_marker_still_trusts_a_live_pid(tmp_path):
    folder = _stale(tmp_path, f"{os.getpid()}\n")  # older versions: no lock to ask
    assert not ownerlease.may_remove(folder, unknown_min_age=0)
