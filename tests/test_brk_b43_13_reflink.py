# SPDX-License-Identifier: GPL-3.0-or-later
import errno
import fcntl
import os

import pytest
from test_directdl_prune import server  # noqa: F401
from test_silverpalace_moves_2512 import BODY, move  # noqa: F401

from nadare.core import directdl as dd


@pytest.mark.parametrize("result", ["clone", "unsupported", "damaged"])
def test_clone_before_copy(move, tmp_path, monkeypatch, result):  # noqa: F811
    srv, plan, old, new = move
    calls = []
    original = fcntl.ioctl

    def clone(dest, request, source, *args):
        if request != 0x40049409:
            return original(dest, request, source, *args)
        calls.append(os.fstat(source).st_ino)
        if result == "unsupported":
            os.write(dest, b"partial clone contents")
            raise OSError(errno.EOPNOTSUPP, "unsupported")
        os.write(dest, BODY if result == "clone" else b"x" * len(BODY))
        return 0

    inode = old.stat().st_ino
    monkeypatch.setattr(fcntl, "ioctl", clone)
    dd.sync(plan, tmp_path)
    assert calls == [inode]
    assert srv.requests == (["/next"] if result == "damaged" else [])
    assert new.read_bytes() == BODY and not old.exists()
    dd.sync(plan, tmp_path)
    assert calls == [inode]
