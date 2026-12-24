# SPDX-License-Identifier: GPL-3.0-or-later
"""Release-signed addresses for existing Kuro readers (#2533)."""

from __future__ import annotations

import json
import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import download, indexfetch, releasesig
from . import Fetch, default_fetch

log = logging.getLogger(__name__)
#: The readers a row may name.
READERS = ("kuro-bundle", "kuro-token")
_ROOT = "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/"


def _allowed(url: str) -> bool:
    return url.startswith(_ROOT) and bool(
        re.fullmatch(r"(?:[\w-]+/)*index\.json", url[len(_ROOT) :], re.ASCII)
    )


@dataclass(frozen=True)
class Source:
    reader: str
    url: str

    def fetcher(self, fetch: Fetch | None) -> Fetch:
        if fetch is not None:
            return fetch

        def get(url, headers=None):
            if url == self.url:
                return default_fetch(url, headers, redirect_allowed=_allowed)
            return default_fetch(url, headers)

        return get


def verified(envelope: object) -> dict:
    """The ``sources`` of a signed document; ``ValueError`` or ``SignatureError`` otherwise."""
    if not isinstance(envelope, dict):
        raise ValueError
    body, signature = envelope.get("body"), envelope.get("signature")
    if not isinstance(body, str) or not isinstance(signature, str):
        raise ValueError
    with tempfile.TemporaryDirectory(prefix="nadare-sources-") as folder:
        target = Path(folder) / "sources.json"
        target.write_bytes(body.encode())
        releasesig.verify_detached(target, signature)
    data = json.loads(body, object_pairs_hook=indexfetch.unique_fields)
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data["version"] != 1
        or not isinstance(data.get("sources"), dict)
    ):
        raise ValueError
    return data["sources"]


def read_row(row: object) -> Source | None:
    """One game's row as a source, or ``None`` when Nadare does not accept it."""
    if not isinstance(row, dict) or not row.keys() <= {"reader", "url", "key"}:
        return None
    reader, url, key = row.get("reader"), row.get("url"), row.get("key")
    if not isinstance(url, str) or reader not in READERS:
        return None
    if "key" in row:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9]{8,64}", key):
            return None
        if url.count("{key}") != 1:
            return None
        url = url.replace("{key}", key)
    return Source(reader, url) if len(url) <= 1024 and _allowed(url) else None


def report_lines(backend: str) -> list[str]:
    """The support report's line on where a Kuro game's file list comes from; else nothing."""
    game = backend.removeprefix("direct-")
    if backend not in ("direct-pgr", "direct-wuwa"):
        return []
    source = lookup(game)
    used = f"override, {source.reader} {source.url}" if source else "built in"
    return [f"Download source: {used}"]


def lookup(game: str) -> Source | None:
    """Only use the verified disk copy when no mirror answered."""
    if game not in ("pgr", "wuwa"):
        return None
    answered = False
    sources = {}

    def read(url):
        nonlocal answered
        try:
            payload = indexfetch.open_bytes(url, timeout=5)
        except download.HTTPStatusError as exc:
            if exc.status in (404, 410):
                answered = True
            raise
        answered = True
        return payload

    def validate(envelope):
        nonlocal sources
        sources = verified(envelope)
        return True

    try:
        result = indexfetch.fetch_json("sources.json", opener=read, validate=validate)
    except indexfetch.IndexUnavailable:
        if answered:
            log.warning("Rejected unsigned or invalid game sources")
        return None
    if result.from_cache and answered:
        log.warning("Ignoring cached game sources after invalid response")
        return None
    if game not in sources:
        return None
    source = read_row(sources[game])
    if source is None:
        log.warning("Ignoring invalid source override for %s", game)
    return source
