# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A small text-only notices feed from the public index.

Old apps can only ever receive index *data*; this gives the project a way to tell users
"this game is broken right now" or "please update" without a release. The feed is a JSON
document (``<index base>/notices.json``)::

    {"notices": [{"id": "endfield-2026-10", "text": "...", "severity": "warn",
                  "below": "0.1.0b11", "kinds": ["direct-endfield"],
                  "link": "https://github.com/frostlinuxdev/nadare/issues/1"}]}

Only text is accepted. The link is shown as a button the user must click, and only on an
allow-listed host. The answer is cached on disk and a failure is silent.

The same document can turn an external translation tool off (#2060)::

    {"external_tools": {"cpdd-en": {"enabled": false, "reason": "..."}}}

Builds that predate it read only ``notices`` and ignore the field. See :func:`tool_switches`.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlparse

from . import atomicfile, download, hosting, paths, updatecheck

log = logging.getLogger(__name__)

CACHE_NAME = "notices.json"
FRESH_SECONDS = 6 * 3600
BACKOFF_SECONDS = 3600
#: After a failed operation the feed is read again when the copy is older than this (#2093).
AFTER_FAILURE_SECONDS = 30 * 60
MAX_NOTICES = 10
MAX_PER_GAME = 5  # rows in a game page's known-issues list (#2093)
MAX_TEXT = 280
MAX_REASON = 200
TOOL_OFF_REASON = "Nadare has turned off this tool for now."
MAX_BYTES = 64 * 1024
SEVERITIES = ("info", "warn", "block")  # least to most severe
_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_KIND_RE = re.compile(r"[a-z0-9-]{1,48}")
_LINK_HOSTS = ("github.com", "frostlinuxdev.github.io")


@dataclass(frozen=True)
class Notice:
    id: str
    text: str
    severity: str = "info"
    link: str | None = None
    below: str | None = None  # applies to running versions older than this
    kinds: tuple[str, ...] = ()  # applies to users who have one of these game kinds
    added: str | None = None  # the date the index recorded, when it records one


def feed_url() -> str:
    """The notices document URL (``""`` when the index is disabled)."""
    base = hosting.index_base()
    return f"{base}notices.json" if base else ""


def _clean_text(value: Any) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in str(value))
    return " ".join(text.split())[:MAX_TEXT]


def _added(value: Any) -> str | None:
    """The recorded date as ``YYYY-MM-DD``, or ``None`` when it is missing or not a date."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return None


def link_allowed(value: Any, feed: str) -> str | None:
    """``value`` when it is an https link on an allowed host, else ``None``.

    Notices and the signed hold list share this one allowlist (#805).
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port:
            return None
    except ValueError:
        return None
    feed_host = (urlparse(feed).hostname or "").lower()
    allowed = {*_LINK_HOSTS, feed_host} - {""}
    return value if (parsed.hostname or "").lower() in allowed else None


def _link(value: Any, feed: str) -> str | None:
    return link_allowed(value, feed)


def _one(raw: Any, feed: str) -> Notice | None:
    if not isinstance(raw, dict):
        return None
    nid = raw.get("id")
    if not isinstance(nid, str) or not _ID_RE.fullmatch(nid):
        return None
    text = _clean_text(raw.get("text") or "")
    severity = raw.get("severity", "info")
    if not text or severity not in SEVERITIES:
        return None
    below = raw.get("below")
    if below is not None and (not isinstance(below, str) or updatecheck.version_key(below) is None):
        return None
    kinds = raw.get("kinds", [])
    if not isinstance(kinds, list) or len(kinds) > 20:
        return None
    if not all(isinstance(k, str) and _KIND_RE.fullmatch(k) for k in kinds):
        return None
    added = _added(raw.get("added", raw.get("added_at")))
    return Notice(
        nid, text, severity, _link(raw.get("link"), feed), below, tuple(kinds), added
    )


def parse(
    document: Any, *, url: str = "", limit: int | None = MAX_NOTICES
) -> list[Notice]:
    """The valid notices in ``document`` (at most ``limit``, ids unique; ``None`` = no cap)."""
    rows = document.get("notices") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        return []
    found: list[Notice] = []
    seen: set[str] = set()
    for raw in rows:
        item = _one(raw, url)
        if item is not None and item.id not in seen:
            seen.add(item.id)
            found.append(item)
        if limit is not None and len(found) >= limit:
            break
    return found


def tool_switches(document: Any) -> dict[str, str]:
    """``{tool id: reason}`` for each tool the document turns off (#2060).

    Only ``"enabled": false`` (a real JSON false) turns a tool off: a missing, garbled or
    wrongly typed field leaves every tool on. The reason is plain text, capped at
    :data:`MAX_REASON` characters; without one a plain sentence stands in. Ids are not checked
    against the known tools here (see :func:`nadare.core.externalpatch.switched_off_in`).
    """
    table = document.get("external_tools") if isinstance(document, dict) else None
    if not isinstance(table, dict):
        return {}
    found: dict[str, str] = {}
    for tool_id, entry in table.items():
        if not isinstance(tool_id, str) or not _ID_RE.fullmatch(tool_id):
            continue
        if not isinstance(entry, dict) or entry.get("enabled") is not False:
            continue
        raw = entry.get("reason")
        reason = _clean_text(raw)[:MAX_REASON] if isinstance(raw, str) else ""
        found[tool_id] = reason or TOOL_OFF_REASON
    return found


def cached_document(url: str | None = None) -> dict[str, Any] | None:
    """The last notices document fetched for ``url`` (the feed by default), read from the
    cache only, or ``None``. Never touches the network and never raises."""
    url = feed_url() if url is None else url
    if not url.startswith("https://"):
        return None
    payload = _read_cache(url).get("payload")
    return payload if isinstance(payload, dict) else None


def applies(item: Notice, running: str, installed_kinds: Iterable[str]) -> bool:
    """Whether ``item`` targets this install (every rule it carries must hold)."""
    if item.below is not None:
        have, limit = updatecheck.version_key(running), updatecheck.version_key(item.below)
        if have is None or limit is None or not have < limit:
            return False
    if item.kinds and not set(item.kinds) & set(installed_kinds):
        return False
    return True


def pick(
    items: Iterable[Notice],
    running: str,
    installed_kinds: Iterable[str],
    *,
    dismissed: Iterable[str],
) -> Notice | None:
    """The most severe applicable notice the user has not dismissed (first wins a tie)."""
    skip = set(dismissed)
    kinds = tuple(installed_kinds)
    best: Notice | None = None
    for item in items:
        if item.id in skip or not applies(item, running, kinds):
            continue
        if best is None or SEVERITIES.index(item.severity) > SEVERITIES.index(best.severity):
            best = item
    return best


def _default_fetch(url: str, timeout: int) -> Any:
    host = (urlparse(url).hostname or "").lower()
    return download.fetch_json(
        url,
        timeout=timeout,
        redirect_allowed=lambda target: (urlparse(target).hostname or "").lower() == host,
    )


def _read_cache(url: str) -> dict[str, Any]:
    try:
        entry = json.loads((paths.cache_dir() / CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return entry if isinstance(entry, dict) and entry.get("url") == url else {}


def _write_cache(entry: dict[str, Any]) -> None:
    path = paths.cache_dir() / CACHE_NAME
    try:
        atomicfile.write(path, json.dumps(entry), make_parent=True)
    except OSError:
        log.debug("could not write the notices cache", exc_info=True)


def for_kind(
    items: Iterable[Notice], running: str, kind: str, *, limit: int = MAX_PER_GAME
) -> list[Notice]:
    """The notices a game page lists as known issues (#2093), most severe first.

    Only notices whose ``kinds`` name ``kind`` (a notice without kinds is for the whole
    launcher and stays in the banner) and whose ``below`` still holds for ``running``.
    Dismissing the banner does not hide one here: it stays until the index drops it.
    Feed order is kept within a severity; at most ``limit`` come back.
    """
    if not kind:
        return []
    found = [x for x in items if kind in x.kinds and applies(x, running, (kind,))]
    found.sort(key=lambda x: -SEVERITIES.index(x.severity))  # stable: feed order kept
    return found[:limit]


def _within(stamp: Any, now: float, seconds: float) -> bool:
    return isinstance(stamp, (int, float)) and 0 <= now - stamp < seconds


def load(
    url: str | None = None,
    *,
    fetch: Callable[[str, int], Any] | None = None,
    now: float | None = None,
    timeout: int = 10,
    limit: int | None = MAX_NOTICES,
    strict: bool = False,
    fresh_seconds: float = FRESH_SECONDS,
) -> list[Notice]:
    """The current notices; cached six hours, one-hour backoff after a failure.

    A failed fetch is silent and falls back to the last good copy, unless
    ``strict`` is set: then it raises, so a command that must tell the user can.
    ``limit`` caps how many notices come back (the banner only ever needs one, but
    ``nadare notices --all`` shows the whole feed). ``fresh_seconds`` is how old the
    cached copy may be (shorter after a failed operation, #2093); the backoff stays.
    """
    url = feed_url() if url is None else url
    if not url.startswith("https://"):
        return []
    now = time.time() if now is None else now
    entry = _read_cache(url)
    good = entry.get("payload") if isinstance(entry.get("payload"), dict) else None
    if good is not None and _within(entry.get("ok_at"), now, fresh_seconds):
        return parse(good, url=url, limit=limit)
    if _within(entry.get("failed_at"), now, BACKOFF_SECONDS):
        return parse(good, url=url, limit=limit)
    try:
        payload = (fetch or _default_fetch)(url, timeout)
        if not isinstance(payload, dict) or len(json.dumps(payload)) > MAX_BYTES:
            raise ValueError("unusable notices document")
    except Exception:  # noqa: BLE001 - a notices feed must never get in the way
        log.debug("notices fetch failed for %s", url, exc_info=True)
        _write_cache(
            {"url": url, "ok_at": entry.get("ok_at"), "failed_at": now, "payload": good}
        )
        if strict:
            raise
        return parse(good, url=url, limit=limit)
    _write_cache({"url": url, "ok_at": now, "failed_at": None, "payload": payload})
    return parse(payload, url=url, limit=limit)


__all__ = [
    "Notice",
    "applies",
    "cached_document",
    "feed_url",
    "for_kind",
    "link_allowed",
    "load",
    "parse",
    "pick",
    "tool_switches",
]
