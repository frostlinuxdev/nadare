# SPDX-License-Identifier: GPL-3.0-or-later
"""A live-process check reads /proc state, so a zombie counts as dead.

In a container without an init that reaps orphans, a killed process stays a zombie and
``os.kill(pid, 0)`` still succeeds. Every production liveness check goes through
``nadare.core.process.pid_alive``, which treats state ``Z`` as gone.
"""

from __future__ import annotations

import ast
import os
import time
from pathlib import Path

import pytest

from nadare.core import process

SRC = Path(__file__).resolve().parents[1] / "src"
ALLOWED = {("nadare/core/process.py", "pid_alive")}


def _raw_zero_signals(source: str, rel: str) -> set[tuple[str, str]]:
    """``(file, enclosing function)`` pairs that call ``os.kill(pid, 0)``."""
    tree = ast.parse(source)
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, where: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = where
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name if where == "<module>" else f"{where}.{child.name}"
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "kill"
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id == "os"
            ):
                sig = child.args[1] if len(child.args) >= 2 else None
                for keyword in child.keywords:
                    if keyword.arg in ("sig", "signal"):
                        sig = keyword.value
                if isinstance(sig, ast.Constant) and sig.value == 0:
                    found.add((rel, where))
            visit(child, inner)

    visit(tree, "<module>")
    return {(rel, func) for rel, func in found if func != "<module>"}


def _raw_uses(src_root: Path) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted((src_root / "nadare").rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        found |= _raw_zero_signals(path.read_text(encoding="utf-8"), rel)
    return found


def test_every_zero_signal_liveness_check_uses_the_shared_helper():
    found = _raw_uses(SRC)
    unlisted = sorted(found - ALLOWED)
    assert not unlisted, (
        "os.kill(pid, 0) treats a zombie as alive; use nadare.core.process.pid_alive(pid): "
        f"{unlisted}"
    )
    assert ALLOWED <= found, "process.pid_alive no longer performs the zero-signal probe"


def test_the_scan_catches_the_old_helper(tmp_path):
    root = tmp_path / "src"
    pkg = root / "nadare" / "core"
    pkg.mkdir(parents=True)
    (pkg / "cleanup.py").write_text(
        "import os\n"
        "def alive(pid):\n"
        "    try:\n"
        "        os.kill(pid, 0)\n"
        "    except OSError:\n"
        "        return False\n"
        "    return True\n",
        encoding="utf-8",
    )
    assert _raw_uses(root) == {("nadare/core/cleanup.py", "alive")}


def test_pid_alive_reads_the_process_state(tmp_path):
    proc = tmp_path / str(os.getpid())
    proc.mkdir()
    stat = proc / "stat"
    stat.write_text(f"{os.getpid()} (nadare-test) Z 1 2 3 4 5\n", encoding="utf-8")
    assert process.pid_alive(os.getpid(), root=tmp_path) is False
    stat.write_text(f"{os.getpid()} (nadare-test) S 1 2 3 4 5\n", encoding="utf-8")
    assert process.pid_alive(os.getpid(), root=tmp_path) is True


@pytest.mark.parametrize("pid", [0, -1])
def test_pid_alive_rejects_non_positive_pids(pid):
    assert process.pid_alive(pid) is False


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="needs /proc process state")
def test_pid_alive_treats_a_real_zombie_as_gone():
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    try:
        deadline = time.monotonic() + 5
        state: str | None = None
        while time.monotonic() < deadline:
            try:
                data = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
                state = data.rsplit(")", 1)[1].split()[0]
            except (OSError, IndexError):
                state = None
            if state == "Z":
                break
            time.sleep(0.01)
        assert state == "Z", "the child did not become a zombie"
        try:
            os.kill(pid, 0)  # the old check: still succeeds on a zombie
            old_says_alive = True
        except ProcessLookupError:
            old_says_alive = False
        assert old_says_alive
        assert process.pid_alive(pid) is False
    finally:
        os.waitpid(pid, 0)
    assert process.pid_alive(pid) is False
