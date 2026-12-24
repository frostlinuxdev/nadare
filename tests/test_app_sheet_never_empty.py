# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared test app's style sheet is never emptied once it was set (#1024).

Emptying it drops Qt's style-sheet style. When a sheet is set again while a dropdown lives, Qt
keeps the dropdown's list in its records after the list is deleted, and the next restyle walks
onto freed memory. Nadare itself only ever swaps one full sheet for another.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

#: Run by pytest in a process of its own: without the guard Qt crashes the process.
SEQUENCE = '''
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from nadare.gui import theme
from nadare.gui.controls import FlatCombo


def test_sequence():
    app = QApplication.instance()
    full = theme.stylesheet()
    for _ in range(6):
        app.setStyleSheet(full)
        window = QWidget()
        layout = QVBoxLayout(window)
        for _ in range(8):
            box = FlatCombo(window)
            box.addItems(["a", "b"])
            layout.addWidget(box)
        window.show()
        for _ in range(4):
            app.processEvents()
        app.setStyleSheet("")
        app.setStyleSheet(full)
        window.deleteLater()
        del window, layout, box
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        app.setStyleSheet(full + "/* again */")
'''


def test_emptying_the_sheet_leaves_a_sheet_that_styles_nothing(restyle_safe):
    old = restyle_safe.styleSheet()
    restyle_safe.setStyleSheet("QLabel { color: red; }")
    restyle_safe.setStyleSheet("")
    left = restyle_safe.styleSheet()
    restyle_safe.setStyleSheet(old)
    assert left.startswith("/*") and left.endswith("*/") and "{" not in left


def test_restoring_an_empty_sheet_does_not_crash_the_next_restyle(tmp_path):
    here = Path(__file__).resolve().parent
    (tmp_path / "conftest.py").write_text(
        "from conftest_shared import _app_restyles_without_gc, _one_qapplication  # noqa: F401\n"
    )
    (tmp_path / "conftest_shared.py").write_text((here / "conftest.py").read_text())
    (tmp_path / "test_sequence.py").write_text(SEQUENCE)
    env = dict(os.environ, MALLOC_PERTURB_="165")  # freed memory is overwritten: no lucky pass
    env["PYTHONPATH"] = os.pathsep.join([str(here.parent / "src"), str(here), str(tmp_path)])
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
         "--rootdir", str(tmp_path), "--basetemp", str(tmp_path / "base"), "test_sequence.py"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]
