# SPDX-License-Identifier: GPL-3.0-or-later
"""Child Python helpers start with ``sys.executable -m <module>``, never ``-c``.

In frozen builds (AppImage, Flatpak) ``sys.executable`` is Nadare itself and ``-c`` is read
as ``--config``. ``-m`` works from source and from the frozen entry point.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def _is_sys_executable(expr: ast.AST, aliases: set[str]) -> bool:
    if (
        isinstance(expr, ast.Attribute)
        and expr.attr == "executable"
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "sys"
    ):
        return True
    return isinstance(expr, ast.Name) and expr.id in aliases


def _frozen_minus_c_uses(source: str, rel: str) -> set[str]:
    tree = ast.parse(source)
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_sys_executable(node.value, set()):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)):
            continue
        for index, element in enumerate(node.elts):
            if not _is_sys_executable(element, aliases):
                continue
            if any(
                isinstance(later, ast.Constant) and later.value == "-c"
                for later in node.elts[index + 1 :]
            ):
                found.add(f"{rel}:{node.lineno}")
    return found


def test_no_frozen_helper_is_started_with_dash_c():
    found: set[str] = set()
    for path in sorted((SRC / "nadare").rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        found |= _frozen_minus_c_uses(path.read_text(encoding="utf-8"), rel)
    assert not found, (
        "Use sys.executable -m <module>; a frozen build parses -c as --config: "
        + ", ".join(sorted(found))
    )


def test_the_scan_catches_the_old_helper():
    old = (
        "import sys\n"
        "def helper():\n"
        "    return [sys.executable, '-c', 'import time; time.sleep(1)']\n"
    )
    assert _frozen_minus_c_uses(old, "x.py") == {"x.py:3"}
    alias = "import sys\npython = sys.executable\ncmd = [python, '-I', '-c', 'code']\n"
    assert _frozen_minus_c_uses(alias, "x.py") == {"x.py:3"}
    good = (
        "import sys\n"
        "def helper():\n"
        "    return [sys.executable, '-m', 'nadare.core.diewithparent']\n"
    )
    assert _frozen_minus_c_uses(good, "x.py") == set()
    system = "python = '/usr/bin/python3'\ncmd = [python, '-I', '-c', 'probe']\n"
    assert _frozen_minus_c_uses(system, "x.py") == set()
