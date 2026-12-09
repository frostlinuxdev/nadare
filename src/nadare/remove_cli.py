# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""``nadare remove`` (moved out of app.py to keep it small, #1601)."""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING

from .core import i18n

if TYPE_CHECKING:
    from .core.config import Config


def run(args: argparse.Namespace, config: Config) -> int:
    """``nadare remove``: drop a game from the library, deleting files only on request."""
    from .core import removal, shortcuts

    name = args.profile
    if not name:
        print(i18n.translate("pass --profile NAME"), file=sys.stderr)
        return 2
    if name not in config.profiles:
        print(
            f"[error] {i18n.translate('no such profile: {name}', name=name)}",
            file=sys.stderr,
        )
        return 1
    profile = dict(config.profiles[name])
    if not getattr(args, "yes", False):
        print(
            i18n.translate("would remove {name}; re-run with --yes to confirm", name=name),
            file=sys.stderr,
        )
        return 1
    delete_trees: list[str] = []
    if getattr(args, "delete_install_dir", False):
        delete_trees.append("install_dir")
    if getattr(args, "delete_prefix", False):
        delete_trees.extend(["prefix", "wineprefix"])
    result = removal.remove_game(
        config,
        name,
        delete_data=getattr(args, "delete_data", False),
        delete_trees=delete_trees,
        delete_backups=getattr(args, "delete_backups", False),
        desktop_dir=shortcuts.desktop_dir(),
        allow_missing_storage=getattr(args, "allow_missing_drive", False),
    )
    if result.profile_kept:
        print(f"kept {name}: a requested deletion was refused or failed")
    else:
        print(i18n.translate("removed {name}", name=name))
    for path in result.shortcuts_removed:
        print(f"  shortcut: {path}")
    if result.data_dir_removed is not None:
        print(f"  data: {result.data_dir_removed}")
    for path in result.trees_removed:
        print(f"  deleted: {path}")
    for warning in result.warnings:
        print(f"  warning: {warning}")
    if (
        result.refused
        and not getattr(args, "allow_missing_drive", False)
        and removal._storage_problem(config, name) is not None
    ):
        # The CLI counterpart of the app's Remove anyway (#2360).
        print("  to remove it anyway, run again with --allow-missing-drive")
    from .core import fgo_selinux

    note = fgo_selinux.single_game_note(profile) if not result.profile_kept else ""
    for line in note.splitlines():
        print(f"  {line}")
    return 1 if result.profile_kept else 0
