# SPDX-License-Identifier: GPL-3.0-or-later
"""#2565: a Windows-format drive (NTFS, exFAT, FAT) is shown in red with a warning.

Everywhere a library or game folder is chosen, a Windows drive is marked as possibly
incompatible and the Linux-drive recommendation (#2555) is shown. Linux drives look as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor

from nadare.core import fstype, paths
from nadare.core.config import Config
from nadare.gui import drive_advice
from nadare.gui.add_game import AddGameDialog
from nadare.gui.libraries_panel import LibrariesPanel
from nadare.gui.library_picker import LibraryPicker
from nadare.gui.quick_install import QuickInstallDialog
from nadare.gui.theme import BAD

WARNING = "may be incompatible"


@pytest.fixture
def drives(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    windows, linux = tmp_path / "windows", tmp_path / "linux"
    windows.mkdir()
    linux.mkdir()
    monkeypatch.setattr(
        fstype,
        "_mount_of",
        lambda p: ("ntfs3", "8:17") if Path(p).is_relative_to(windows) else ("ext4", "259:2"),
    )
    cfg = Config.load(tmp_path / "config.json")
    return cfg, windows, linux


def _add_libraries(cfg, windows, linux):
    from nadare.core import libraries

    libraries.add_library(cfg, linux)
    libraries.add_library(cfg, windows, allow_game_files_only=True)
    cfg.save()


def test_warning_text_names_the_risk_and_the_linux_recommendation():
    text = drive_advice.windows_drive_warning()
    assert WARNING in text
    assert "recommend a Linux drive" in text


def test_is_windows_library(drives):
    _cfg, windows, linux = drives
    assert drive_advice.is_windows_library(str(windows))
    assert not drive_advice.is_windows_library(str(linux))
    assert not drive_advice.is_windows_library("")  # the Default library on ext4


def test_libraries_panel_marks_windows_rows_red(drives, qtbot):
    cfg, windows, linux = drives
    _add_libraries(cfg, windows, linux)
    panel = LibrariesPanel()
    qtbot.addWidget(panel)
    panel.load(cfg)
    rows = {row.path: row for row in panel.rows()}
    assert WARNING in rows[windows].label.text()
    assert BAD in rows[windows].label.styleSheet()
    assert WARNING in rows[windows].label.toolTip()
    assert WARNING not in rows[linux].label.text()
    assert BAD not in rows[linux].label.styleSheet()


def test_library_picker_marks_windows_items_red(drives, qtbot):
    cfg, windows, linux = drives
    _add_libraries(cfg, windows, linux)
    picker = LibraryPicker(cfg, "Move game", include_default=False)
    qtbot.addWidget(picker)
    items = [picker.list.item(i) for i in range(picker.list.count())]
    win = next(
        i
        for i in items
        if i.data(Qt.ItemDataRole.UserRole) == str(windows) or str(windows) in i.toolTip()
    )
    lin = next(
        i
        for i in items
        if i.data(Qt.ItemDataRole.UserRole) == str(linux) or str(linux) in i.toolTip()
    )
    assert WARNING in win.text()
    assert win.foreground().color() == QColor(BAD)
    assert WARNING not in lin.text()
    assert lin.foreground().color() != QColor(BAD)


def test_quick_install_marks_windows_library_red(drives, qtbot):
    _cfg, windows, linux = drives
    dialog = QuickInstallDialog(
        "Game",
        notice="",
        describe=lambda path: (path or "/default", "1 GB free", ""),
        libraries=[("Linux", str(linux)), ("Windows", str(windows))],
    )
    qtbot.addWidget(dialog)
    combo = dialog.library_combo
    assert WARNING not in combo.itemText(0)
    assert WARNING in combo.itemText(1)
    assert combo.itemData(1, Qt.ItemDataRole.ForegroundRole) == QColor(BAD)
    assert BAD not in combo.styleSheet()
    combo.setCurrentIndex(1)
    assert BAD in combo.styleSheet()
    combo.setCurrentIndex(0)
    assert BAD not in combo.styleSheet()


def test_add_game_folder_on_windows_drive_is_red(drives, monkeypatch, qtbot):
    cfg, windows, linux = drives
    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog)
    dialog.folder.setText(str(windows / "Game"))
    dialog._update_free_space()
    assert WARNING in dialog.folder_free.text()
    assert BAD in dialog.folder_free.styleSheet()
    dialog.folder.setText(str(linux / "Game"))
    dialog._update_free_space()
    assert WARNING not in dialog.folder_free.text()
    assert BAD not in dialog.folder_free.styleSheet()
