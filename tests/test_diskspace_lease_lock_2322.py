# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 architecture 9 (part 3): the reservation lease guards itself.

``_hold_instance_lease`` read and replaced the process-global ``_LEASE`` safely only
because its one caller held ``diskspace._LOCK``. Two threads calling it directly could
both open the lease file; the second flock on the same file then failed and that
reservation lost its instance record.
"""

from __future__ import annotations

import os
import threading
import time

from nadare.core import diskspace


def test_concurrent_callers_share_one_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(diskspace, "_lease_path", lambda instance: tmp_path / f"{instance}.lock")
    monkeypatch.setattr(diskspace, "_LEASE", None)
    real_open = os.open
    opened: list[int] = []

    def slow_open(*args, **kwargs):
        time.sleep(0.05)  # widen the window between the check and the store
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(diskspace.os, "open", slow_open)
    start = threading.Barrier(6)
    results: list[bool] = []

    def hold():
        start.wait()
        results.append(diskspace._hold_instance_lease())

    threads = [threading.Thread(target=hold) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    try:
        assert results == [True] * 6
        assert len(opened) == 1
    finally:
        lease = diskspace._LEASE
        if lease is not None:
            os.close(lease[1])
        monkeypatch.setattr(diskspace, "_LEASE", None)
