# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Clear Nadare's work folders inside a game's folder (#2594)."""

from __future__ import annotations

from pathlib import Path


def clear_scratch(folder: Path) -> None:
    """Best-effort removal of a work folder; never enters a drive or folder mounted inside it.

    ``shutil.rmtree`` deletes the contents of a mount below it. What stays is found by the
    caller, which needs an empty folder to go on.
    """
    from . import removal  # late: removal reaches the download modules

    removal.delete_tree(Path(folder))
