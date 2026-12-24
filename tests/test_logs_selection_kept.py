# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Logs window keeps what the reader marked while new lines come in."""

from __future__ import annotations

import os

import pytest
from PyQt6.QtWidgets import QApplication

from nadare.gui.logs_dialog import LogsDialog

HEAD = "===== 2026-10-26T10:00:01 launch (G) | nadare 0.1.0b12 =====\n"


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "G-launch.log"
    path.write_text(
        HEAD + "first\nerror: one\nsecond\nsecond\nerror: two\nlast\n", encoding="utf-8"
    )
    return path


def _dialog(log):
    return LogsDialog(["G"], profile="G", operation="launch", directory=log.parent, follow=False)


def _append(path, text):
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)
    stamp = os.stat(path).st_mtime_ns + 1_000_000
    os.utime(path, ns=(stamp, stamp))


def _lines(dlg):
    run = dlg.tree.topLevelItem(0)
    return [run.child(i) for i in range(run.childCount())]


def _line(dlg, text, nth=0):
    return [item for item in _lines(dlg) if item.text(0).endswith(text)][nth]


def test_marked_lines_stay_marked_when_the_log_grows(qapp, log):
    dlg = _dialog(log)
    _line(dlg, "first").setSelected(True)
    _line(dlg, "second", 1).setSelected(True)
    before = dlg.selected_text()
    _append(log, "more\n")
    dlg._tick()
    assert "more" in dlg.current_text()
    assert dlg.selected_text() == before
    marked = [i for i, item in enumerate(_lines(dlg)) if item.isSelected()]
    assert marked == [_lines(dlg).index(_line(dlg, "first")),
                      _lines(dlg).index(_line(dlg, "second", 1))]


def test_the_current_line_stays_current(qapp, log):
    dlg = _dialog(log)
    dlg.tree.setCurrentItem(_line(dlg, "second"))
    _append(log, "more\n")
    dlg._tick()
    assert dlg.tree.currentItem() is _line(dlg, "second")


def test_jump_to_error_goes_on_from_the_shown_error(qapp, log):
    dlg = _dialog(log)
    dlg._jump_to_error()
    first = dlg.tree.currentItem().text(0)
    _append(log, "more\n")
    dlg._tick()
    dlg._jump_to_error()
    assert dlg.tree.currentItem().text(0) != first


def test_nothing_marked_still_copies_everything(qapp, log):
    dlg = _dialog(log)
    _append(log, "more\n")
    dlg._tick()
    assert not dlg.tree.selectedItems()
    assert dlg.selected_text() == dlg.current_text()


def test_marked_lines_a_search_hides_are_dropped(qapp, log):
    dlg = _dialog(log)
    _line(dlg, "first").setSelected(True)
    dlg.search.setText("second")
    dlg._search_now()
    assert not dlg.tree.selectedItems()


def test_marked_lines_are_copied_in_the_order_shown(qapp, log):
    dlg = _dialog(log)
    _line(dlg, "last").setSelected(True)
    _line(dlg, "first").setSelected(True)
    text = dlg.selected_text()
    assert text.index("first") < text.index("last")


def test_a_marked_run_with_its_lines_is_copied_once(qapp, log):
    dlg = _dialog(log)
    dlg.tree.selectAll()
    assert dlg.selected_text().count("first") == 1
