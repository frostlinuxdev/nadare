# SPDX-License-Identifier: GPL-3.0-or-later
"""A worker that dies under ``--dist loadfile`` does not leave the run waiting forever.

pytest-timeout ends a hung test by ending its xdist worker (#2154). pytest-xdist 3.8's
loadfile scheduler then put every file of that worker back on the queue, the finished ones
too, so the replacement worker was sent a file with nothing left to run, never reported back,
and the run sat at 99 % until the CI step cutoff ("context deadline exceeded"). It also queued
the test that hung for a second run. ``tests/_xdist_loadfile.py`` requeues only the unfinished
tests of the file that was running, without the one that crashed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("xdist")
pytest.importorskip("pytest_timeout")

TESTS = Path(__file__).resolve().parent


def _suite(tmp_path: Path) -> Path:
    (tmp_path / "conftest.py").write_text(
        f"import sys\nsys.path.insert(0, {str(TESTS)!r})\n"
        "from _xdist_loadfile import pytest_xdist_make_scheduler  # noqa: F401\n",
        encoding="utf-8",
    )
    for i in range(4):
        (tmp_path / f"test_ok{i}.py").write_text(
            "import time\n\n"
            "def test_a():\n    time.sleep(0.3)\n\n"
            "def test_b():\n    time.sleep(0.3)\n",
            encoding="utf-8",
        )
    (tmp_path / "test_zz_hang.py").write_text(
        "import time\n\n"
        "def test_stuck():\n    time.sleep(60)\n\n"
        "def test_after_the_stuck_one():\n    pass\n",
        encoding="utf-8",
    )
    return tmp_path


def _run(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-rf",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-o",
            "timeout=2",
            "-o",
            "timeout_method=thread",
            "-n",
            "2",
            "--dist",
            "loadfile",
            str(_suite(tmp_path)),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=50,
    )


@pytest.mark.timeout(55)
def test_a_crashed_worker_under_loadfile_ends_the_run_and_names_the_test(tmp_path):
    run = _run(tmp_path)
    out = run.stdout + run.stderr
    assert run.returncode == 1, out
    assert "crashed while running 'test_zz_hang.py::test_stuck'" in out, out
    # The crashed test ran once; every other test, the one after it in its file too, passed.
    assert "1 failed, 9 passed" in out, out
    assert out.count("node down") == 1, out
