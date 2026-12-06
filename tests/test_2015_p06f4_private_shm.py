# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2015 P06 F4: the Sandbox gives the game its own /dev/shm and /var/tmp, like its own /tmp.

``--dev-bind / /`` shows the whole host; only /tmp, the home and the runtime dir were made
private. A game could read or leave files in the host's shared memory (/dev/shm) and its
persistent temp folder (/var/tmp), and keep them after it quit: Endfield's umu fix links 64
fixed names into /dev/shm (#1954). Both are now empty tmpfs mounts that go when the game
quits. Wine's own files there (esync) come from a wineserver in the same namespace, as with
/tmp. The per-game ``sandbox_host_tmp`` opt-out shares all three again. A game folder under
/var/tmp is bound back like any other.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest
from test_sandbox_tmp_pid_1593 import _flags, _run_inside, prefix, real_bwrap

from nadare.core import gamesandbox

__all__ = ["prefix", "real_bwrap"]  # fixtures, imported for pytest

SHARED = [p for p in ("/dev/shm", "/var/tmp") if Path(p).is_dir()]


def _tmpfs_targets(flags: list[str]) -> list[str]:
    return [flags[i + 1] for i, flag in enumerate(flags) if flag == "--tmpfs"]


@pytest.mark.parametrize("path", SHARED)
def test_the_default_sandbox_hides_the_hosts_shared_temp(prefix, path):
    flags = _flags(gamesandbox.wrap(["true"], {}, prefix=prefix)[0])
    target = str(Path(path).resolve())
    assert target in _tmpfs_targets(flags)
    # After the root bind, or the root bind would show the host's again.
    at = next(i for i, f in enumerate(flags) if f == "--tmpfs" and flags[i + 1] == target)
    assert at > flags.index("--dev-bind")


@pytest.mark.parametrize("path", SHARED)
def test_host_tmp_shares_them_again(prefix, path):
    flags = _flags(gamesandbox.wrap(["true"], {}, prefix=prefix, host_tmp=True)[0])
    assert str(Path(path).resolve()) not in _tmpfs_targets(flags)


def test_a_game_folder_under_var_tmp_is_bound_back(tmp_path, monkeypatch):
    if not Path("/var/tmp").is_dir():
        pytest.skip("no /var/tmp")
    game = Path("/var/tmp").resolve() / f"nadare-p06f4-{uuid.uuid4().hex}"
    game.mkdir()
    try:
        flags = _flags(gamesandbox.wrap(["true"], {}, prefix=tmp_path / "pfx", install_dir=game)[0])
        tmpfs_at = flags.index(str(Path("/var/tmp").resolve()))
        binds = [i for i, f in enumerate(flags) if f == str(game)]
        assert binds and min(binds) > tmpfs_at
    finally:
        game.rmdir()


def test_real_private_dev_shm(prefix, real_bwrap):
    if not Path("/dev/shm").is_dir() or not os.access("/dev/shm", os.W_OK):
        pytest.skip("no writable /dev/shm")
    marker = Path("/dev/shm") / f"nadare-p06f4-host-{uuid.uuid4().hex}"
    left = Path("/dev/shm") / f"nadare-p06f4-game-{uuid.uuid4().hex}"
    marker.write_text("host only")
    code = (
        "import pathlib, sys;"
        "assert not pathlib.Path(sys.argv[1]).exists(), 'host /dev/shm is visible';"
        "pathlib.Path(sys.argv[2]).write_text('x');"
        "print('ok')"
    )
    argv, env = gamesandbox.wrap(
        [sys.executable, "-c", code, str(marker), str(left)],
        dict(os.environ),
        prefix=prefix,
        bwrap=real_bwrap,
    )
    try:
        assert _run_inside(argv, env).strip() == "ok"
        assert not left.exists()  # what the game wrote went with its Sandbox
    finally:
        marker.unlink()
        left.unlink(missing_ok=True)
