# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Helpers and constants shared by the parts of nadare.gui.settings.

Split out of :mod:`nadare.gui.settings`; the code is unchanged.
"""

from __future__ import annotations

import re
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
)

from ...core import graphics, monitors
from ..i18n import tr

#: Options every game page lists but only people who know what they do should touch:
#: shown under "Show advanced options", whatever the backend says.
GAME_SUBTITLE = "How this game is installed, launched and displayed."

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _fill_monitor_combo(combo: QComboBox, saved: Any = None) -> None:
    """Fill ``combo`` with Auto and the connected monitors.

    A saved name that is not connected here (a config copied from another PC) stays
    in the list, marked, so saving does not silently drop the choice.
    """
    name = str(saved or "").strip()
    combo.clear()
    combo.addItem("Auto", "")
    listed = set()
    for monitor in monitors.connected():
        combo.addItem(monitor.label, monitor.name)
        listed.add(monitor.name)
    if name and name != "auto" and name not in listed:
        combo.addItem(f"{name} (not connected)", name)


def _gpu_label(gpu: graphics.GpuDevice) -> str:
    """The combo text: the card's name and, when known, what kind of card it is."""
    if gpu.kind in ("integrated", "discrete"):
        return f"{gpu.name} ({tr(gpu.kind)})"  # i18n: dynamic (the two keys above)
    return gpu.name


def _fill_gpu_combo(combo: QComboBox, saved: Any = None) -> None:
    """Fill ``combo`` with Automatic and every card this machine has (#1947).

    A saved key that is not here (the card was removed, or a config copied from
    another PC) stays in the list, marked, so saving does not silently drop it.
    The launch falls back to Automatic while the card is absent.
    """
    key = str(saved or "").strip()
    combo.clear()
    combo.addItem(tr("Automatic"), "")
    listed: set[str] = set()
    try:
        found = graphics.enumerate_gpus()
    except Exception:  # noqa: BLE001 - a probe failure must not block Settings
        found = ()
    for gpu in found:
        combo.addItem(_gpu_label(gpu), gpu.key)
        listed.add(gpu.key)
    if key and key not in listed:
        combo.addItem(f"{key} ({tr('not present')})", key)
    for index in range(1, combo.count()):
        # The picker may be narrower than a long card name; the tooltip shows all of it.
        combo.setItemData(index, combo.itemText(index), Qt.ItemDataRole.ToolTipRole)


def _text_to_env(text: str, warnings: list[str] | None = None) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines into a mapping (blank lines ignored).

    A non-empty line without an ``=`` is reported through ``warnings`` instead
    of disappearing silently; the valid lines are still returned.
    """
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and _ENV_NAME.fullmatch(key):
            out[key] = value.strip()
        elif sep and key and warnings is not None:
            warnings.append(
                f"Environment: '{key}' is not a valid variable name (letters, digits and "
                "underscores, not starting with a digit), so the line was not saved."
            )
        elif warnings is not None:
            warnings.append(
                f"Environment: '{line}' is not KEY=VALUE, so it was not saved. "
                "Add an = sign or remove the line."
            )
    return out
