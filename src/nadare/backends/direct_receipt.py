# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The update receipt: what a direct-game update downloaded vs the publisher's size (#1252).

Split out of ``direct.py`` to keep that module under its size limit.
"""

from __future__ import annotations

from ..core import diskspace

#: An update this many times the publisher's own size (plus 1 GiB) is reported (#1252).
RECEIPT_LIMIT = 2


def update_receipt(
    old: str, new: str, *, patch_bytes: int, whole_bytes: int, publisher_bytes: int
) -> tuple[str, str]:
    """``(log line, warning or "")`` for an update: what it downloaded vs the publisher's size."""
    total = patch_bytes + whole_bytes
    text = (
        f"update {old} -> {new}: downloaded {diskspace.human_size(total)} "
        f"(patches {diskspace.human_size(patch_bytes)}, whole files "
        f"{diskspace.human_size(whole_bytes)})"
    )
    if publisher_bytes <= 0:
        return text, ""
    text += f"; the publisher's own update is about {diskspace.human_size(publisher_bytes)}"
    if total > RECEIPT_LIMIT * publisher_bytes + 2**30:
        return text, (
            f"this update downloaded {diskspace.human_size(total)}, far more than the "
            f"publisher's own {diskspace.human_size(publisher_bytes)}. Please send a Support "
            "report so we can fix it."
        )
    return text, ""
