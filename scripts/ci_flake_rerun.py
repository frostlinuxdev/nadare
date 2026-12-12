#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Rerun a failed CI test step's failures once when all of them are known flakes (#2412).

Usage: ci_flake_rerun.py EXIT JUNIT [--list FILE] [--root DIR] [--pytest CMD]

EXIT is the exit code of the test step's pytest run and JUNIT its ``--junitxml`` report. The
failures are rerun once, serially, only when pytest reported test failures (exit 1), there are
at most MAX_RERUN of them, and every one is listed in ``ci/flaky-tests.txt`` (a node id, or a
test file for all its tests). Otherwise the step fails with EXIT, as without this script.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_RERUN = 5


def _node_id(classname: str, name: str, root: Path) -> str:
    """Turn a JUnit (classname, name) back into a pytest node id."""
    parts = classname.split(".")
    for cut in range(len(parts), 0, -1):
        path = "/".join(parts[:cut]) + ".py"
        if (root / path).is_file():
            return "::".join([path, *parts[cut:], name])
    return "::".join(["/".join(parts) + ".py", name])


def _failures(junit: Path, root: Path) -> list[str]:
    tree = ET.parse(junit)
    out = []
    for case in tree.iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            out.append(_node_id(case.get("classname", ""), case.get("name", ""), root))
    return out


def _listed(node_id: str, entries: list[str]) -> bool:
    return any(
        node_id == e or node_id.startswith(e + "::") or node_id.startswith(e + "[") for e in entries
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("exit_code", type=int)
    ap.add_argument("junit", type=Path)
    root_default = Path(__file__).resolve().parents[1]
    ap.add_argument("--list", type=Path, default=root_default / "ci" / "flaky-tests.txt")
    ap.add_argument("--root", type=Path, default=root_default)
    ap.add_argument("--pytest", default=f"{sys.executable} -m pytest")
    args = ap.parse_args(argv)

    if args.exit_code == 0:
        return 0
    if args.exit_code != 1:
        print(f"pytest exited {args.exit_code} (not test failures): no rerun")
        return args.exit_code
    try:
        failed = _failures(args.junit, args.root)
    except (OSError, ET.ParseError) as exc:
        print(f"no readable test report ({exc}): no rerun")
        return 1
    if not failed:
        print("pytest failed but the report names no failed test: no rerun")
        return 1
    if len(failed) > MAX_RERUN:
        print(f"{len(failed)} failed tests, more than {MAX_RERUN}: not a flake, no rerun")
        return 1
    entries = [
        line.strip()
        for line in args.list.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    unlisted = [n for n in failed if not _listed(n, entries)]
    if unlisted:
        print("failed tests not on the flaky list (no rerun):")
        for n in unlisted:
            print(f"  {n}")
        return 1

    for n in failed:
        print(f"::warning::known flaky test failed, rerunning it once (#2412): {n}")
    cmd = [*shlex.split(args.pytest), "-q", "-p", "no:xdist", *failed]
    return subprocess.run(cmd, cwd=args.root).returncode


if __name__ == "__main__":
    raise SystemExit(main())
