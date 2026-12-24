#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Write and check the index's ``notices.json`` before it is pushed.

Every Nadare build since b21 reads this feed, and each one drops a row it cannot read
without a word, or ignores a filter it does not know (and then shows the notice to everyone).
``check`` reads the feed the way the builds do and says what would go wrong; ``add`` and
``remove`` edit it and refuse a result that ``check`` calls an error::

    python scripts/notice.py check ../nadare-index/notices.json --current 0.1.0b40
    python scripts/notice.py add ../nadare-index/notices.json --id nte-voice \\
        --text "Character voices are silent ..." --severity warn --kinds direct-nte \\
        --fixed-in 0.1.0b41 --until 2027-01-31 \\
        --link https://github.com/frostlinuxdev/nadare/issues/11
    python scripts/notice.py remove ../nadare-index/notices.json nte-voice

Committing and pushing the index is left to the caller. Exit status: 0 = fine (warnings are
printed), 1 = an error, nothing written.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from nadare.core import notices, updatecheck

#: Where the feed is served; links on its host are allowed too.
FEED_URL = "https://index.nadare.app/notices.json"
#: The newest release that knows none of ``above``, ``packaging``, ``fixed_in``, ``until`` or
#: ``requires``: builds up to it ignore those fields.
LAST_WITHOUT_NEW_FIELDS = "0.1.0b40"
#: Filters that narrow who sees a notice; without them an old build shows it to everyone.
NARROWING = ("above", "packaging")

Finding = tuple[str, str]  # (level, message): level is "error" or "warning"


def _why_dropped(raw: Any) -> str:
    """Why a build drops ``raw`` (it is assumed to be dropped)."""
    if not isinstance(raw, dict):
        return "is not an object"
    nid = raw.get("id")
    if not isinstance(nid, str) or not notices._ID_RE.fullmatch(nid):
        return "has no valid id (letters, digits, . _ -, at most 64)"
    if not notices._clean_text(raw.get("text") or ""):
        return "has no text"
    if raw.get("severity", "info") not in notices.SEVERITIES:
        return f"has a severity other than {', '.join(notices.SEVERITIES)}"
    requires = raw.get("requires", [])
    if not isinstance(requires, list) or not set(requires) <= set(notices.SUPPORTED_FILTERS):
        return "names a filter in requires that no build knows"
    for key in ("below", "above", "fixed_in"):
        value = raw.get(key)
        if value is not None and updatecheck.version_key(value) is None:
            return f"has a {key} that is not a version"
    if raw.get("until") is not None and notices._added(raw.get("until")) is None:
        return "has an until that is not a YYYY-MM-DD date"
    return "has kinds or packaging that are not short lists of names"


def _older(version: str, than: str) -> bool:
    a, b = updatecheck.version_key(version), updatecheck.version_key(than)
    return a is not None and b is not None and a <= b


def check(
    document: Any,
    *,
    url: str = FEED_URL,
    today: date | None = None,
    current: str | None = None,
) -> list[Finding]:
    """What would go wrong with ``document`` on the builds that read it."""
    today = today or date.today()
    rows = document.get("notices") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        return [("error", "the document has no notices list")]
    found: list[Finding] = []
    seen: set[str] = set()
    good = 0
    for index, raw in enumerate(rows):
        name = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else ""
        label = f"notice {name!r}" if name else f"notice #{index + 1}"
        parsed = notices.parse({"notices": [raw]}, url=url)
        if not parsed:
            found.append(("error", f"{label} {_why_dropped(raw)}: every build drops it"))
            continue
        item = parsed[0]
        good += 1
        if item.id in seen:
            found.append(("error", f"{label}: duplicate id, builds keep only the first"))
        seen.add(item.id)
        if len(" ".join(str(raw.get("text")).split())) > notices.MAX_TEXT:
            found.append(("error", f"{label}: text is longer than {notices.MAX_TEXT} characters"))
        if raw.get("link") is not None and item.link is None:
            found.append(
                ("error", f"{label}: link is not https on an allowed host, builds drop it")
            )
        requires = set(raw.get("requires", []))
        for field in NARROWING:
            if raw.get(field) is None:
                continue
            if field not in requires:
                found.append(("error", f"{label}: {field} needs requires: [{field!r}]"))
            found.append(
                (
                    "warning",
                    f"{label}: builds up to {LAST_WITHOUT_NEW_FIELDS} ignore {field} "
                    "and show it to everyone",
                )
            )
        if item.until is not None:
            if "until" not in requires:
                found.append(
                    (
                        "warning",
                        f"{label}: builds up to {LAST_WITHOUT_NEW_FIELDS} ignore until "
                        "and keep showing it after that day",
                    )
                )
            if today.isoformat() > item.until:
                found.append(("warning", f"{label}: ended on {item.until}, remove it"))
        if (
            item.fixed_in is not None
            and item.below is None
            and _older(item.fixed_in, LAST_WITHOUT_NEW_FIELDS)
        ):
            found.append(
                (
                    "error",
                    f"{label}: fixed_in {item.fixed_in} needs below {item.fixed_in!r} too, "
                    f"builds up to {LAST_WITHOUT_NEW_FIELDS} do not know fixed_in",
                )
            )
        if current:
            for key in ("below", "fixed_in"):
                limit = getattr(item, key)
                if limit is not None and _older(limit, current):
                    found.append(
                        ("warning", f"{label}: stale, {key} {limit} is at or under {current}")
                    )
    if good > notices.MAX_NOTICES:
        found.append(
            ("warning", f"{good} notices: older builds read only the first {notices.MAX_NOTICES}")
        )
    return found


def _row(args: argparse.Namespace, today: date) -> dict[str, Any]:
    row: dict[str, Any] = {"id": args.id, "text": args.text, "severity": args.severity}
    if args.kinds:
        row["kinds"] = args.kinds
    if args.packaging:
        row["packaging"] = args.packaging
    for key in ("below", "above", "fixed_in", "until", "link"):
        value = getattr(args, key)
        if value:
            row[key] = value
    if args.fixed_in and not args.below and _older(args.fixed_in, LAST_WITHOUT_NEW_FIELDS):
        row["below"] = args.fixed_in  # what older builds read instead
    requires = [field for field in NARROWING if field in row]
    if requires:
        row["requires"] = requires
    row["added"] = today.isoformat()
    return row


def _load(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"{path} is not a JSON object")
    document.setdefault("notices", [])
    return document


def _report(found: list[Finding], stream: Any) -> bool:
    for level, message in found:
        print(f"{level}: {message}", file=stream)
    return not any(level == "error" for level, _ in found)


def main(argv: list[str] | None = None, *, today: date | None = None) -> int:
    today = today or date.today()
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="say what builds would do with the feed")
    p_check.add_argument("feed", type=Path)
    p_check.add_argument("--current", help="the newest release, to find stale notices")
    p_add = sub.add_parser("add", help="add one notice")
    p_add.add_argument("feed", type=Path)
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--text", required=True)
    p_add.add_argument("--severity", default="info", choices=notices.SEVERITIES)
    p_add.add_argument("--kinds", nargs="+", default=[])
    p_add.add_argument("--packaging", nargs="+", default=[], choices=notices.PACKAGINGS)
    p_add.add_argument("--below")
    p_add.add_argument("--above")
    p_add.add_argument("--fixed-in", dest="fixed_in")
    p_add.add_argument("--until")
    p_add.add_argument("--link")
    p_remove = sub.add_parser("remove", help="remove one notice by id")
    p_remove.add_argument("feed", type=Path)
    p_remove.add_argument("id")
    args = parser.parse_args(argv)

    try:
        document = _load(args.feed)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.command == "check":
        found = check(document, today=today, current=args.current)
        if not found:
            print(f"ok: {len(document['notices'])} notices")
        return 0 if _report(found, sys.stdout) else 1

    if args.command == "add":
        document["notices"] = [*document["notices"], _row(args, today)]
    else:
        before = len(document["notices"])
        document["notices"] = [
            r for r in document["notices"] if not (isinstance(r, dict) and r.get("id") == args.id)
        ]
        if len(document["notices"]) == before:
            print(f"error: no notice {args.id!r}", file=sys.stderr)
            return 1
    found = check(document, today=today)
    if not _report(found, sys.stderr):
        print("error: nothing written", file=sys.stderr)
        return 1
    args.feed.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", "utf-8")
    print(f"wrote {args.feed} ({len(document['notices'])} notices)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
