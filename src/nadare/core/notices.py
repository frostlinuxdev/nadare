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

Filters (every one a notice carries must hold; a notice without filters is for everyone):

- ``below``: running versions older than this; ``above``: this version and newer (#2379).
  Both use :func:`nadare.core.updatecheck.version_key`, so together they make a range.
- ``kinds``: users who have one of these game kinds.
- ``packaging``: ``"flatpak"`` and/or ``"appimage"``; how this Nadare was installed (#2379).
  A run from source or pip is neither, so it never matches.

IMPORTANT for whoever writes the feed: builds ignore fields they do not know, so an old build
shows a notice to EVERYONE when it does not know the filter that was meant to narrow it.
Every notice that uses ``above``, ``packaging`` or any filter added later must list them in
``requires``::

    {"id": "fp-32bit", "text": "...", "above": "0.1.0b34", "packaging": ["flatpak"],
     "requires": ["above", "packaging"]}

A build drops a notice whose ``requires`` names a filter it does not support
(:data:`SUPPORTED_FILTERS`). Builds before #2379 do not know ``requires`` either, so a narrowed
notice can still reach those; pair it with ``above`` to say so plainly in the text, or accept it.
Add a new filter's name to :data:`SUPPORTED_FILTERS` in the same change that applies it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlparse

from . import atomicfile, download, hosting, indexfetch, paths, sandbox, updatecheck

log = logging.getLogger(__name__)

CACHE_NAME = "notices.json"
FRESH_SECONDS = 15 * 60
BACKOFF_SECONDS = 3600
#: After a failed operation the feed is read again when the copy is older than this (#2093).
AFTER_FAILURE_SECONDS = FRESH_SECONDS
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
PACKAGINGS = ("flatpak", "appimage")
#: The filters :func:`applies` knows; a notice whose ``requires`` names another is dropped.
SUPPORTED_FILTERS = ("below", "kinds", "above", "packaging", "fixed_in", "until")


@dataclass(frozen=True)
class Notice:
    id: str
    text: str
    severity: str = "info"
    link: str | None = None
    below: str | None = None  # applies to running versions older than this
    kinds: tuple[str, ...] = ()  # applies to users who have one of these game kinds
    added: str | None = None  # the date the index recorded, when it records one
    above: str | None = None  # applies to running versions at or past this (#2379)
    packaging: tuple[str, ...] = ()  # applies to these installs only, see :func:`running_packaging`
    fixed_in: str | None = None  # the release that fixes it: hidden from there on, update offered
    until: str | None = None  # the last day it is shown (``YYYY-MM-DD``)


def running_packaging() -> str:
    """How this Nadare runs: ``"flatpak"``, ``"appimage"``, or ``""`` (source, pip, other)."""
    if sandbox.in_flatpak():
        return "flatpak"
    if os.environ.get("APPIMAGE"):
        return "appimage"
    return ""


def _names(value: Any, allowed: Iterable[str] | None = None) -> tuple[str, ...] | None:
    """A short list of names (only ``allowed`` ones when given), or None when malformed."""
    if not isinstance(value, list) or len(value) > 20:
        return None
    if not all(isinstance(x, str) and _KIND_RE.fullmatch(x) for x in value):
        return None
    if allowed is not None and not set(value) <= set(allowed):
        return None
    return tuple(value)


def _version(raw: dict, key: str) -> tuple[bool, str | None]:
    value = raw.get(key)
    if value is None:
        return True, None
    if not isinstance(value, str) or updatecheck.version_key(value) is None:
        return False, None
    return True, value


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
    # A filter this build does not support: skip, never show to everyone (#2379).
    requires = raw.get("requires", [])
    if (
        not isinstance(requires, list)
        or not all(isinstance(x, str) for x in requires)
        or not set(requires) <= set(SUPPORTED_FILTERS)
    ):
        return None
    good_below, below = _version(raw, "below")
    good_above, above = _version(raw, "above")
    if not (good_below and good_above):
        return None
    kinds = _names(raw.get("kinds", []))
    packagings = _names(raw.get("packaging", []), PACKAGINGS)
    if kinds is None or packagings is None:
        return None
    good_fixed, fixed_in = _version(raw, "fixed_in")
    if not good_fixed:
        return None
    until = raw.get("until")
    if until is not None:
        until = _added(until)
        if until is None:
            return None
    added = _added(raw.get("added", raw.get("added_at")))
    return Notice(
        nid,
        text,
        severity,
        _link(raw.get("link"), feed),
        below,
        kinds,
        added,
        above,
        packagings,
        fixed_in,
        until,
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


def reaches(item: Notice) -> str:
    """Describe all audience restrictions, including both ends of the version range."""
    parts = []
    if item.above is not None:
        parts.append(f"{item.above} or newer")
    if item.below is not None:
        parts.append(f"below {item.below}")
    if item.fixed_in is not None:
        parts.append(f"fixed in {item.fixed_in}")
    if item.until is not None:
        parts.append(f"until {item.until}")
    if item.packaging:
        parts.append(", ".join(item.packaging))
    if item.kinds:
        parts.append(", ".join(item.kinds))
    return "; ".join(parts) or "all games"


def applies(
    item: Notice,
    running: str,
    installed_kinds: Iterable[str],
    *,
    packaging: str | None = None,
    today: date | None = None,
) -> bool:
    """Whether ``item`` targets this install (every rule it carries must hold).

    ``packaging`` defaults to the running Nadare's own (:func:`running_packaging`);
    ``today`` to the local date (for ``until``).
    """
    if item.fixed_in is not None:
        have, fixed = updatecheck.version_key(running), updatecheck.version_key(item.fixed_in)
        if have is None or fixed is None or not have < fixed:
            return False
    if item.until is not None:
        day = date.today() if today is None else today
        if day.isoformat() > item.until:
            return False
    if item.below is not None:
        have, limit = updatecheck.version_key(running), updatecheck.version_key(item.below)
        if have is None or limit is None or not have < limit:
            return False
    if item.above is not None:
        have, start = updatecheck.version_key(running), updatecheck.version_key(item.above)
        if have is None or start is None or have < start:
            return False
    if item.packaging:
        package = running_packaging() if packaging is None else packaging
        if package not in item.packaging:
            return False
    if item.kinds and not set(item.kinds) & set(installed_kinds):
        return False
    return True


def update_fixes(item: Notice, offered: str | None) -> bool:
    """Whether updating to ``offered`` (the release the update check found) fixes ``item``."""
    if item.fixed_in is None or not offered:
        return False
    have, fixed = updatecheck.version_key(offered), updatecheck.version_key(item.fixed_in)
    return have is not None and fixed is not None and have >= fixed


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


def _default_fetch(url: str, timeout: int, headers=None) -> tuple[Any, dict]:
    received = {}
    data = indexfetch.open_bytes(
        url, timeout=timeout, max_bytes=MAX_BYTES, headers=headers, response_headers=received
    )
    return json.loads(data), {
        key: received[key] for key in ("etag", "last-modified") if key in received
    }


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
    """The current notices; cached 15 minutes, one-hour backoff after a failure.

    A failed fetch is silent and falls back to the last good copy, unless
    ``strict`` is set: then it raises, so a command that must tell the user can.
    ``limit`` caps how many notices come back (the banner only ever needs one, but
    ``nadare notices --all`` shows the whole feed). ``fresh_seconds`` is how old the
    cached copy may be (zero at startup); the backoff stays.
    """
    url = feed_url() if url is None else url
    if not url.startswith("https://"):
        return []
    now = time.time() if now is None else now
    entry = _read_cache(url)
    good = entry.get("payload") if isinstance(entry.get("payload"), dict) else None
    if _within(entry.get("failed_at"), now, BACKOFF_SECONDS):
        if strict:
            raise OSError("previous fetch failed, waiting before retrying")
        return parse(good, url=url, limit=limit)
    if good is not None and _within(entry.get("ok_at"), now, fresh_seconds):
        return parse(good, url=url, limit=limit)
    validators = {"etag": "If-None-Match", "last-modified": "If-Modified-Since"}
    headers = {
        header: value for field, header in validators.items()
        if good is not None and isinstance(value := entry.get(field), str)
        and value and not re.search(r"[\x00-\x1f\x7f]", value)
    }
    metadata = {}
    try:
        if fetch:
            payload = fetch(url, timeout)
        else:
            try:
                payload, metadata = _default_fetch(url, timeout, headers)
            except download.HTTPStatusError as exc:
                if exc.status != 304 or not headers:
                    raise
                payload = good
                metadata = {key: entry[key] for key in validators if key in entry}
        if not isinstance(payload, dict) or len(json.dumps(payload)) > MAX_BYTES:
            raise ValueError("unusable notices document")
    except Exception:  # noqa: BLE001 - a notices feed must never get in the way
        log.debug("notices fetch failed for %s", url, exc_info=True)
        _write_cache(
            {**entry, "url": url, "failed_at": now, "payload": good}
        )
        if strict:
            raise
        return parse(good, url=url, limit=limit)
    _write_cache({**metadata, "url": url, "ok_at": now, "failed_at": None, "payload": payload})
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
    "reaches",
    "running_packaging",
    "tool_switches",
    "update_fixes",
]
