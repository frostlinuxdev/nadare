# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Signed backup release lists for third-party patchers in the Nadare index (#2329).

Used ONLY as a last online backup when the GitHub API (and, for sums-file tools,
the ``releases/latest`` redirect) cannot answer. The GitHub API stays the primary
source.

Index files
-----------
For each :class:`nadare.core.externalpatch.ExternalTool`, the index carries two
files under ``external/``:

- ``external/<tool.id>.json`` — UTF-8 JSON body (at most 64 KiB).
- ``external/<tool.id>.json.asc`` — detached ASCII-armoured OpenPGP signature
  (at most 16 KiB) made with Nadare's release key (:data:`nadare.core.releasesig.RELEASE_KEY`).

Document format (``format: 1``)::

    {
      "format": 1,
      "tool": "cpdd-en",
      "repo": "Lani27/azur-promilia-english-patch",
      "generated_at": "2026-12-07T00:00:00Z",
      "releases": [
        {
          "tag": "patcher-v0.6.30",
          "file": "AzurPromiliaEnglish.exe",
          "url": "https://github.com/Lani27/azur-promilia-english-patch/releases/download/patcher-v0.6.30/AzurPromiliaEnglish.exe",
          "sha256": "<64 lowercase hex digits>"
        }
      ]
    }

Validation rules
----------------
- The detached signature is verified over the exact body bytes BEFORE JSON is parsed.
- Duplicate JSON keys are refused.
- ``format`` must be integer ``1``; ``tool`` and ``repo`` must match the requested tool.
- ``releases`` must be a non-empty list; every entry must carry:
  - ``tag`` matching the tool's ``tag_prefix`` and version-tag syntax,
  - ``file`` matching the tool's expected asset name (``zip_asset`` formatted with ``tag``,
    or ``exe_asset``),
  - ``url`` on GitHub's release-download path for the tool's own repo
    (``https://github.com/<tool.repo>/releases/download/<tag>/<file>``),
  - ``sha256`` of 64 lowercase hex digits.
- Mirrors never mix a body from one mirror with a signature from another. The last
  verified ``(body, signature)`` pair is cached on disk under :mod:`nadare.core.indexfetch`'s
  cache tree and re-verified on every offline read.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import atomicfile, hosting, indexfetch, releasesig

if TYPE_CHECKING:
    from .externalpatch import ExternalTool, Release

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
_MAX_BODY_BYTES = 65536
_MAX_SIG_BYTES = 16384
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON field: {key!r}")
        out[key] = value
    return out


def expected_asset_name(tool: ExternalTool, tag: str) -> str:
    """The release asset filename expected for ``tool`` at ``tag``."""
    return tool.zip_asset.format(tag=tag) if tool.zip_asset else tool.exe_asset


def validate_document(doc: Any, tool: ExternalTool) -> list[Release]:
    """Validate a parsed index document for ``tool``; return releases newest first."""
    from . import externalpatch as ep

    if not isinstance(doc, dict):
        raise ValueError("index document must be a JSON object")
    if type(doc.get("format")) is not int or doc["format"] != FORMAT_VERSION:
        raise ValueError("unsupported external index format version")
    if doc.get("tool") != tool.id:
        raise ValueError("index document tool id does not match")
    if doc.get("repo") != tool.repo:
        raise ValueError("index document repo does not match")
    generated_at = doc.get("generated_at")
    if generated_at is not None:
        if not isinstance(generated_at, str):
            raise ValueError("generated_at must be an ISO-8601 string")
        parsed = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("generated_at needs a timezone")
    rows = doc.get("releases")
    if not isinstance(rows, list) or not rows:
        raise ValueError("index document has no releases")

    found: list[tuple[tuple[int, ...], Release]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("release entry must be an object")
        tag = row.get("tag")
        if not ep._is_version_tag(tool, tag):
            raise ValueError(f"unusable release tag: {tag!r}")
        assert isinstance(tag, str)
        expected_file = expected_asset_name(tool, tag)
        if row.get("file") != expected_file:
            raise ValueError(f"unexpected asset filename for {tag}: {row.get('file')!r}")
        expected_url = f"https://github.com/{tool.repo}/releases/download/{tag}/{expected_file}"
        url = row.get("url")
        if not isinstance(url, str) or not ep._github_only(url) or url != expected_url:
            raise ValueError(f"refused release URL for {tag}")
        sha = row.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise ValueError(f"invalid sha256 for {tag}")
        key = ep._version_key(tag, tool.tag_prefix)
        found.append((key, ep.Release(tag=tag, exe_url=url, sums_url="", sha256=sha)))

    found.sort(key=lambda item: item[0], reverse=True)
    unique: list[Release] = []
    seen: set[str] = set()
    for _key, rel in found:
        if rel.tag not in seen:
            seen.add(rel.tag)
            unique.append(rel)
    return unique


def _verify_and_parse(body: bytes, signature: bytes, tool: ExternalTool) -> list[Release]:
    if not body or len(body) > _MAX_BODY_BYTES:
        raise ValueError("invalid external index body size")
    if not signature or len(signature) > _MAX_SIG_BYTES:
        raise ValueError("invalid external index signature size")
    sig_text = signature.decode("ascii")
    with tempfile.TemporaryDirectory(prefix="nadare-external-sig-") as folder:
        target = Path(folder) / f"{tool.id}.json"
        target.write_bytes(body)
        releasesig.verify_detached(target, sig_text)
    doc = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_pairs)
    return validate_document(doc, tool)


def _write_cached(base: str, rel: str, body: bytes, signature: bytes) -> None:
    try:
        atomicfile.write(indexfetch.cache_path(base, rel), body, make_parent=True)
        atomicfile.write(indexfetch.cache_path(base, rel + ".asc"), signature, make_parent=True)
    except OSError as exc:
        log.debug("cannot cache signed external index %s: %s", rel, exc)


def load_releases(
    tool: ExternalTool,
    *,
    timeout: int = 10,
    max_cache_age: float = indexfetch.MAX_CACHE_AGE_SECONDS,
) -> list[Release] | None:
    """Fetch and verify ``external/<tool.id>.json`` from index mirrors or last good cache.

    Returns ``None`` when the index is disabled or no mirror/cached copy yields a valid
    signed document.
    """
    bases = [base for base in hosting.index_bases() if base.startswith("https://")]
    if not bases:
        return None
    rel = indexfetch._check_rel(f"external/{tool.id}.json")

    for base in bases:
        try:
            body = indexfetch.open_bytes(base + rel, timeout=timeout, max_bytes=_MAX_BODY_BYTES)
            sig = indexfetch.open_bytes(
                base + rel + ".asc", timeout=timeout, max_bytes=_MAX_SIG_BYTES
            )
            releases = _verify_and_parse(body, sig, tool)
        except Exception as exc:  # noqa: BLE001 - fall through to the next mirror
            log.debug("external index rejected for %s%s: %s", base, rel, exc)
            continue
        _write_cached(base, rel, body, sig)
        return releases

    now = time.time()
    for base in bases:
        body_path = indexfetch.cache_path(base, rel)
        sig_path = indexfetch.cache_path(base, rel + ".asc")
        try:
            mtime = body_path.stat().st_mtime
            if not indexfetch._usable_age(now - mtime, max_cache_age):
                continue
            body = body_path.read_bytes()
            sig = sig_path.read_bytes()
            releases = _verify_and_parse(body, sig, tool)
        except Exception as exc:  # noqa: BLE001 - try next cached mirror
            log.debug("cached external index unusable for %s: %s", rel, exc)
            continue
        log.debug("external %s: using last good signed index copy from disk", tool.id)
        return releases

    return None


__all__ = ["FORMAT_VERSION", "expected_asset_name", "load_releases", "validate_document"]
