# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared guidance for Windows-format game destinations (#2555, #2565)."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QLabel, QListWidgetItem

from ..core import fstype
from ..core import libraries as core_libraries
from .i18n import tr
from .theme import BAD

#: Marks a Windows drive in lists and labels (#2565).
MARK = "⚠"


def linux_drive_hint() -> str:
    return tr("We recommend a Linux drive for faster loading and to keep the whole game together.")


def windows_drive_tag() -> str:
    """Short tag after a library's name in a list (#2565)."""
    return f"{MARK} " + tr("Windows drive: may be incompatible")


def windows_drive_warning() -> str:
    """The full warning, for tooltips and hints (#2565)."""
    return (
        f"{MARK} "
        + tr(
            "Windows drive (NTFS, exFAT or FAT): may be incompatible. Wine prefixes and some "
            "games can break here."
        )
        + " "
        + linux_drive_hint()
    )


def is_windows_library(folder: str | Path) -> bool:
    """Whether games installed into this library land on a Windows drive (``""`` = Default)."""
    if not str(folder):
        return fstype.is_windows_format(core_libraries.default_root())
    return fstype.is_windows_format(Path(folder) / core_libraries.NADARE_DIR)


def red_style() -> str:
    return f"color: {BAD};"


def mark_label(label: QLabel, windows: bool) -> None:
    label.setStyleSheet(red_style() if windows else "")


def mark_item(item: QListWidgetItem) -> None:
    item.setForeground(QColor(BAD))
    tip = item.toolTip()
    item.setToolTip(f"{tip}\n{windows_drive_warning()}" if tip else windows_drive_warning())
