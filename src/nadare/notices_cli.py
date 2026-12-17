# SPDX-License-Identifier: GPL-3.0-or-later
"""``nadare notices [--all]``: the index notices feed (#2156), kept out of ``app.py`` (#1601)."""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING, Any

from . import __version__

if TYPE_CHECKING:
    from .core import notices


def add_arguments(sp: argparse.ArgumentParser) -> None:
    """The arguments of ``nadare notices``."""
    sp.add_argument(
        "--all",
        action="store_true",
        help="list every notice, including ones this install would not show",
    )


def run(args: argparse.Namespace, config: Any, fetch: Any = None) -> int:
    """``nadare notices [--all]``: what the index notices feed carries (#2156).

    ``--all`` lists every valid notice the served feed has; without it, only the
    notices that apply to this install (version, packaging, installed game kinds).
    A notice whose ``below`` or ``fixed_in`` is at or under the running version is marked
    stale: no user of this version would be shown it. One past its ``until`` date is marked
    ended.
    """
    from datetime import date

    from .core import notices, updatecheck

    url = notices.feed_url()
    if not url:
        print("[error] the notices feed is turned off", file=sys.stderr)
        return 1
    try:
        items = notices.load(url, fetch=fetch, limit=None, strict=True)
    except Exception as exc:  # noqa: BLE001 - one line, never a traceback
        reason = " ".join((str(exc) or type(exc).__name__).split())
        print(f"[error] could not fetch the notices: {reason}", file=sys.stderr)
        return 1

    def short(value: str, width: int) -> str:
        return value if len(value) <= width else value[: width - 3].rstrip() + "..."

    def stale(item: notices.Notice) -> bool:
        running = updatecheck.version_key(__version__)
        for limit in (item.below, item.fixed_in):
            key = updatecheck.version_key(limit)
            if key is not None and running is not None and key <= running:
                return True
        return False

    def ended(item: notices.Notice) -> bool:
        return item.until is not None and date.today().isoformat() > item.until

    if not args.all:
        kinds = {str(p.get("backend") or "") for p in config.profiles.values()}
        items = [item for item in items if notices.applies(item, __version__, kinds)]
    if not items:
        print("no notices in the index" if args.all else "no notices for this install")
        return 0

    show_added = any(item.added for item in items)
    headers = ["ID", "SEVERITY", "REACHES", *(["ADDED"] if show_added else []), "NOTICE"]
    cells: list[tuple[list[str], str]] = []
    for item in items:
        row = [item.id, item.severity, notices.reaches(item)]
        if show_added:
            row.append(item.added or "")
        row.append(short(item.text, 70))
        mark = "  [stale]" if stale(item) else "  [ended]" if ended(item) else ""
        cells.append((row, mark))
    widths = [
        max(len(headers[i]), *(len(row[i]) for row, _ in cells)) for i in range(len(headers))
    ]
    print("  ".join(value.ljust(widths[i]) for i, value in enumerate(headers)).rstrip())
    for row, mark in cells:
        line = "  ".join(
            value.ljust(widths[i]) if i < len(row) - 1 else value
            for i, value in enumerate(row)
        )
        print(line + mark)
    return 0
