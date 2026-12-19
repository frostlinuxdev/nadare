# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Fetch index JSON from any configured mirror, falling back to the last good copy.

Every mirror is tried in turn; the first valid document is cached on disk so a
total outage still yields the data that last worked, clearly marked as stale.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import atomicfile, download, hosting, paths

log = logging.getLogger(__name__)

MAX_CACHE_AGE_SECONDS = 30 * 24 * 3600

#: How far ahead of the clock a saved copy may be dated before it is treated as expired.
_CLOCK_SKEW_SECONDS = 3600


class IndexUnavailable(Exception):
    """No mirror answered and no usable cached copy exists."""


@dataclass(frozen=True)
class IndexResult:
    data: Any
    from_cache: bool
    source: str


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _check_rel(rel: str) -> str:
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", "..") for p in parts):
        raise ValueError(f"unsafe index path: {rel!r}")
    return rel


def cache_path(base: str, rel: str) -> Path:
    return paths.cache_dir() / "index" / hashlib.sha256(base.encode()).hexdigest()[:12] / rel


def _write_cache(path: Path, payload: bytes) -> None:
    try:
        atomicfile.write(path, payload, make_parent=True)
    except OSError as exc:
        log.debug("cannot cache %s: %s", path, exc)


def _parse(payload: bytes, validate: Callable[[Any], Any] | None) -> tuple[bool, Any]:
    try:
        data = json.loads(payload.decode("utf-8"))
        if validate is not None and not validate(data):
            return False, None
    except Exception:  # noqa: BLE001 - any unreadable or rejected document
        return False, None
    return True, data


def looks_like_pins_doc(data: Any) -> bool:
    return isinstance(data, dict) and (
        isinstance(data.get("sha256"), list) or isinstance(data.get("url"), str)
    )


def open_bytes(url: str, timeout: int = 10, max_bytes: int = 65536, *,
               headers: dict[str, str] | None = None,
               response_headers: dict[str, str] | None = None) -> bytes:
    """Fetch a small document through the hardened opener.

    Redirects must stay https and on the same host as ``url`` (no downgrade, no
    hop elsewhere), and a response over ``max_bytes`` is refused.
    """
    origin = (urlparse(url).hostname or "").lower()

    def _hop_ok(target: str) -> bool:
        hop = urlparse(target)
        return hop.scheme == "https" and (hop.hostname or "").lower() == origin

    extra = {"headers": headers} if headers else {}
    with download.http_open(url, timeout=timeout, redirect_allowed=_hop_ok, **extra) as response:
        if response_headers is not None:
            response_headers.update(
                (key.lower(), value) for key, value in getattr(response, "headers", {}).items()
            )
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise download.DownloadError(f"index document too large (over {max_bytes} bytes) for {url}")
    return data


def fetch_json(
    rel: str,
    *,
    validate: Callable[[Any], Any] | None = None,
    timeout: int = 10,
    opener: Callable[[str], bytes] | None = None,
    max_bytes: int = 65536,
    max_cache_age: float = MAX_CACHE_AGE_SECONDS,
    prefer_mirror: bool = False,
) -> IndexResult:
    rel = _check_rel(rel)
    fetch = opener or (lambda url: open_bytes(url, timeout=timeout, max_bytes=max_bytes))
    bases = [base for base in hosting.index_bases() if base.startswith("https://")]
    if prefer_mirror and "NADARE_INDEX_BASE" not in os.environ:
        bases.sort(key=lambda base: base != "https://index.nadare.app/")
    if not bases:
        raise IndexUnavailable("the index is disabled")

    for base in bases:
        url = base + rel
        try:
            payload = fetch(url)
        except Exception as exc:  # noqa: BLE001 - try the next mirror
            log.debug("index fetch failed for %s: %s", url, exc)
            continue
        ok, data = _parse(payload, validate)
        if not ok:
            log.debug("index document rejected: %s", url)
            continue
        _write_cache(cache_path(base, rel), payload)
        return IndexResult(data, False, url)

    for base in bases:
        cached = cache_path(base, rel)
        try:
            mtime = cached.stat().st_mtime
            if not _usable_age(time.time() - mtime, max_cache_age):
                continue
            payload = cached.read_bytes()
        except OSError:
            continue
        ok, data = _parse(payload, validate)
        if not ok:
            continue
        log.warning(
            "index: using the saved copy of %s from %s (no mirror answered)",
            rel,
            datetime.fromtimestamp(mtime, tz=UTC).isoformat(),
        )
        return IndexResult(data, True, "")

    raise IndexUnavailable(f"no mirror answered and no usable cached {rel}")


_version_lock = threading.Lock()
_version_docs: dict[tuple[str, ...], tuple[float, dict]] = {}


def version_document(rel: str, *, entry: str = "latest") -> dict:
    """Share a small index across staggered checks. An offline copy is not a new answer."""
    key = (rel, *hosting.index_bases())

    def valid(data):
        if not isinstance(data, dict):
            return False
        if entry == "latest":
            return type(data.get(entry)) is int and data[entry] > 0
        row = data.get(entry)
        return isinstance(row, dict) and bool(row.get("version") or row.get("sha256"))

    with _version_lock:
        stamp, doc = _version_docs.get(key, (0, {}))
        if stamp and 0 <= time.time() - stamp < 120 and (not doc or valid(doc)):
            return doc
        try:
            result = fetch_json(rel, validate=valid, prefer_mirror=True, timeout=4)
        except IndexUnavailable:
            doc = {}
        else:
            doc = {} if result.from_cache else result.data
        _version_docs[key] = time.time(), doc
        return doc


def _usable_age(age: float, limit: float) -> bool:
    """Whether a saved copy ``age`` seconds old may still be served.

    Too old is refused; so is one dated well ahead of the clock, which would never expire (a
    wrong clock); a small step back is tolerated. Both read paths use this one rule (#859).
    """
    return -_CLOCK_SKEW_SECONDS <= age <= limit


def read_cached(rel: str, *, validate: Callable[[Any], Any] | None = None) -> Any | None:
    """The last good copy of ``rel`` from disk (no network at all), or ``None``.

    For callers that must answer at once and refresh later; a copy older than
    :data:`MAX_CACHE_AGE_SECONDS` is not used, like in :func:`fetch_json`.
    """
    rel = _check_rel(rel)
    for base in hosting.index_bases():
        if not base.startswith("https://"):
            continue
        cached = cache_path(base, rel)
        try:
            if not _usable_age(time.time() - cached.stat().st_mtime, MAX_CACHE_AGE_SECONDS):
                continue
            payload = cached.read_bytes()
        except OSError:
            continue
        ok, data = _parse(payload, validate)
        if ok:
            return data
    return None


__all__ = [
    "unique_fields",
    "IndexResult",
    "IndexUnavailable",
    "MAX_CACHE_AGE_SECONDS",
    "cache_path",
    "fetch_json",
    "looks_like_pins_doc",
    "open_bytes",
    "read_cached",
]
