# SPDX-License-Identifier: GPL-3.0-or-later
"""A hung test fails on its own and is named, not held to the CI step cutoff (#2154).

Without a per-test limit one stuck test kept a runner busy until the pytest step's 25-minute
cutoff, and the log said only "context deadline exceeded". pytest-timeout ends that test after
a minute, dumps every thread's stack and names it; the step cutoff stays as a lower backstop
for hangs outside a test.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"

#: The CI-file check holds for the internal tree only (see tests/test_lockfile.py).
internal_ci = pytest.mark.skipif(
    not (ROOT / "TESTING.md").is_file(),
    reason="public tree: its CI is kept by hand",
)


def _pytest_ini() -> dict:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["tool"]["pytest"]["ini_options"]


def test_every_test_has_a_time_limit_of_a_few_minutes_at_most():
    ini = _pytest_ini()
    assert 0 < int(ini["timeout"]) <= 120
    # "thread" also ends a test stuck in C code or a blocking call, and dumps every thread.
    assert ini["timeout_method"] == "thread"


def test_pytest_timeout_is_a_dev_dependency():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev = data["project"]["optional-dependencies"]["dev"]
    assert any(re.match(r"pytest-timeout\b", dep) for dep in dev), dev


def test_a_hung_test_fails_and_is_named(tmp_path):
    (tmp_path / "test_hang.py").write_text(
        "import time\n\ndef test_stuck_forever():\n    time.sleep(30)\n", encoding="utf-8"
    )
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-o",
            "timeout=2",
            "-o",
            "timeout_method=thread",
            "--rootdir",
            str(tmp_path),
            str(tmp_path / "test_hang.py"),
        ],
        capture_output=True,
        text=True,
        timeout=25,
        cwd=tmp_path,
    )
    out = run.stdout + run.stderr
    assert run.returncode != 0, out
    assert "Timeout" in out, out
    assert "test_stuck_forever" in out, out


@internal_ci
def test_the_pytest_step_cutoff_is_a_backstop_not_the_limit():
    lines = CI.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if "python -m pytest" in line and "-m lifecycle" not in line:
            window = lines[max(0, i - 3) : i]
            limits = [
                int(m.group(1)) for w in window if (m := re.search(r"timeout-minutes:\s*(\d+)", w))
            ]
            assert limits, f"no timeout-minutes above: {line}"
            assert limits[-1] <= 15, line
            return
    raise AssertionError("main pytest step not found")
