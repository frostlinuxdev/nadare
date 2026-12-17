# SPDX-License-Identifier: GPL-3.0-or-later
"""``scripts/dev.sh fmt <file>`` formats only that file; bare ``fmt`` formats the tree dirs.

The old wrapper appended ``src tests packaging`` after any file argument, so formatting one
file rewrote the whole tree.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV = ROOT / "scripts" / "dev.sh"


def _run_fmt(tmp_path: Path, *args: str) -> list[str]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "dev.sh"
    script.write_text(DEV.read_text(encoding="utf-8"), encoding="utf-8")
    script.chmod(0o755)
    log = tmp_path / "args.txt"
    fake_python = tmp_path / ".venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$NADARE_DEV_ARGS"\n',
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    env = dict(os.environ, NADARE_DEV_ARGS=str(log))
    done = subprocess.run(
        ["bash", str(script), "fmt", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return log.read_text(encoding="utf-8").splitlines()


def test_fmt_with_a_file_only_formats_that_file(tmp_path):
    assert _run_fmt(tmp_path, "src/nadare/app.py") == [
        "-m",
        "ruff",
        "format",
        "src/nadare/app.py",
    ]


def test_fmt_without_arguments_formats_the_source_directories(tmp_path):
    assert _run_fmt(tmp_path) == ["-m", "ruff", "format", "src", "tests", "packaging"]
