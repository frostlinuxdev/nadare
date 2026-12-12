# SPDX-License-Identifier: GPL-3.0-or-later
"""A running worker survives its controller being destroyed (CI "node down" crashes).

A window dropped while one of its backend workers still ran destroyed the controller, and
with it the running QThread child: Qt aborts the whole process ("QThread: Destroyed while
thread is still running"). In the test suite that killed an xdist worker with no traceback.
The scenario runs in a subprocess so the abort shows up as a failed exit code.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtCore import QCoreApplication  # noqa: F401
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

_SRC = Path(__file__).resolve().parents[1] / "src"

_SCRIPT = textwrap.dedent(
    """
    import sys, threading
    from pathlib import Path
    from PyQt6.QtCore import QCoreApplication, QEvent
    from nadare.core.config import Config
    from nadare.gui import workers

    app = QCoreApplication([])
    release = threading.Event()
    started = threading.Event()

    def run(self):
        started.set()
        release.wait(10)

    workers.BackendWorker.run = run
    config = Config.load(Path(sys.argv[1]) / "config.json")
    config.add_profile("p", backend="wine", title="P")
    controller = workers.BackendController(config)
    assert controller._spawn("p", "status")
    worker = controller._workers["p"]
    assert started.wait(5)

    controller.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    del controller

    assert worker.isRunning()
    release.set()
    assert worker.wait(5000)
    app.processEvents()
    print("survived")
    """
)


def test_destroying_the_controller_leaves_a_running_worker_alive(tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(_SRC))
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "survived" in done.stdout
