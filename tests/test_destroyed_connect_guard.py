# SPDX-License-Identifier: GPL-3.0-or-later
"""``destroyed`` connects to a bound slot of a live QObject, never a Python callable.

A lambda or ``functools.partial`` connected to a QObject's ``destroyed`` signal can crash
PyQt while the object is being collected. Use a ``@pyqtSlot`` method on an independent
QObject receiver instead.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtCore import QCoreApplication, QEvent, QObject
except Exception:  # noqa: BLE001 - PyQt6 may be missing
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.gui import workers

ROOT = Path(__file__).resolve().parents[1]
GUI = ROOT / "src" / "nadare" / "gui"


def _destroyed_connects(source: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    tree = ast.parse(source)
    bad: list[tuple[int, str]] = []
    good: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "connect"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "destroyed"
            and node.args
        ):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Attribute):
            good.append((node.lineno, ast.unparse(arg)))
        else:
            bad.append((node.lineno, ast.unparse(arg)))
    return bad, good


def test_destroyed_connects_only_bound_slot_methods():
    problems: list[str] = []
    for path in sorted(GUI.rglob("*.py")):
        bad, _good = _destroyed_connects(path.read_text(encoding="utf-8"))
        for line, expression in bad:
            problems.append(f"{path.relative_to(ROOT)}:{line}: {expression}")
    assert not problems, (
        "Connect destroyed to a @pyqtSlot method of a live QObject, never a lambda, plain "
        "function or functools.partial: " + "; ".join(problems)
    )


def test_the_scan_flags_lambdas_and_partials():
    old = (
        "self.destroyed.connect(lambda: cleanup())\n"
        "worker.destroyed.connect(functools.partial(pop, key))\n"
    )
    bad, good = _destroyed_connects(old)
    assert [expr for _line, expr in bad] == [
        "lambda: cleanup()",
        "functools.partial(pop, key)",
    ]
    assert not good
    new = (
        "self.destroyed.connect(self._signals.cancel_live)\nworker.destroyed.connect(slot.forget)\n"
    )
    bad, good = _destroyed_connects(new)
    assert not bad and [expr for _line, expr in good] == [
        "self._signals.cancel_live",
        "slot.forget",
    ]


def test_the_worker_slot_forgets_a_destroyed_worker():
    app = QCoreApplication.instance() or QCoreApplication([])
    target = QObject()
    key = id(target)
    workers._running[key] = target  # type: ignore[assignment]
    slot = workers._WorkerSlot(key)
    workers._running_receivers[key] = slot
    target.destroyed.connect(slot.forget)
    target.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    assert key not in workers._running
    assert key not in workers._running_receivers
