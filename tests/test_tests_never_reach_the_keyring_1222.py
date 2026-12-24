# SPDX-License-Identifier: GPL-3.0-or-later
"""Work that outlives its test still cannot reach the desktop's keyring or session bus."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_the_block_is_on_the_process_not_only_on_each_test():
    code = (
        "import os, sys; sys.path.insert(0, sys.argv[1]); import conftest; "
        "print(os.environ['NADARE_NO_KEYRING'], os.path.exists("
        "os.environ['DBUS_SESSION_BUS_ADDRESS'].removeprefix('unix:path=')))"
    )
    env = {k: v for k, v in os.environ.items() if k != "NADARE_NO_KEYRING"}
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/"  # a path that exists: must be replaced
    tests = Path(__file__).parent
    done = subprocess.run(
        [sys.executable, "-c", code, str(tests)],
        env=env, cwd=tests, capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.stdout.split() == ["1", "False"], done.stderr[-500:]
