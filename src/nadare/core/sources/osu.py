# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The official osu!(lazer) Linux build, as one AppImage.

osu!(lazer) publishes every release on GitHub with the file, its size and a ``sha256:``
digest per asset, so no pinned per-version table is needed. The stable stream is the tag
ending ``-lazer``; ``-tachyon`` builds are prereleases of the unstable stream and are never
offered. The answer is cached for an hour, like the coming-soon feed, because the
unauthenticated GitHub API has a small hourly limit.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from .. import atomicfile, paths
from ..directdl import DirectError
from ..events import Cancelled
from ..runners import GITHUB_API, _github_asset_host_allowed
from . import Fetch, default_fetch

log = logging.getLogger(__name__)

REPO = "ppy/osu"
#: GitHub returns the newest release first; 30 covers a run of -tachyon prereleases (#2127).
RELEASES_URL = GITHUB_API.format(repo=REPO) + "?per_page=30"
#: The Linux artefact the client ships; the only file Nadare installs.
ASSET_NAME = "osu.AppImage"
#: The stable client's release tag; tachyon builds end ``-tachyon``.
STABLE_SUFFIX = "-lazer"

CACHE_NAME = "osu-release.json"
FRESH_SECONDS = 3600

_SHA256 = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class Release:
    """One installable osu!(lazer) build."""

    version: str
    url: str
    size: int
    #: Lowercase hex, without the ``sha256:`` prefix GitHub sends.
    sha256: str


def _digest(asset: dict[str, Any], version: str) -> str:
    """The asset's sha256 from GitHub's ``digest`` field, or a clear error."""
    value = asset.get("digest")
    if not isinstance(value, str) or not value:
        raise DirectError(
            f"osu!: release {version} does not publish a checksum for {ASSET_NAME}, so "
            "Nadare will not install it. Try again later; if it keeps happening, report it."
        )
    algorithm, _, hexdigest = value.partition(":")
    if algorithm.lower() != "sha256" or not _SHA256.fullmatch(hexdigest):
        raise DirectError(f"osu!: release {version} publishes a checksum that is not a sha256")
    return hexdigest.lower()


def _asset(release: dict[str, Any], version: str) -> dict[str, Any]:
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise DirectError(f"osu!: release {version} lists no files")
    for asset in assets:
        if isinstance(asset, dict) and asset.get("name") == ASSET_NAME:
            return asset
    raise DirectError(f"osu!: release {version} has no {ASSET_NAME} file")


def parse(document: Any) -> Release:
    """The newest stable lazer release in a GitHub releases answer (a list)."""
    if not isinstance(document, list):
        raise DirectError("osu!: the release answer is not a list")
    for release in document:
        if not isinstance(release, dict):
            continue
        version = release.get("tag_name")
        if not isinstance(version, str) or not version.endswith(STABLE_SUFFIX):
            continue
        if release.get("prerelease") or release.get("draft"):
            continue
        asset = _asset(release, version)
        url = asset.get("browser_download_url")
        if not isinstance(url, str) or not _github_asset_host_allowed(url):
            raise DirectError(f"osu!: release {version} does not download from GitHub")
        size = asset.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise DirectError(f"osu!: release {version} does not say how large {ASSET_NAME} is")
        return Release(version, url, size, _digest(asset, version))
    raise DirectError(
        "osu!: no stable osu!(lazer) release in the answer (only prereleases or other "
        "streams). Try again later."
    )


def _within(stamp: Any, now: float, seconds: float) -> bool:
    return isinstance(stamp, (int, float)) and 0 <= now - stamp < seconds


def _read_cache() -> dict[str, Any] | None:
    try:
        entry = json.loads((paths.cache_dir() / CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return entry if isinstance(entry, dict) else None


def _cached_release(entry: dict[str, Any] | None) -> Release | None:
    """The release a cache entry holds, or ``None`` when it is damaged."""
    if not isinstance(entry, dict):
        return None
    version, url, size, sha256 = (
        entry.get("version"),
        entry.get("url"),
        entry.get("size"),
        entry.get("sha256"),
    )
    if not (
        isinstance(version, str)
        and version.endswith(STABLE_SUFFIX)
        and isinstance(url, str)
        and _github_asset_host_allowed(url)
        and isinstance(size, int)
        and not isinstance(size, bool)
        and size > 0
        and isinstance(sha256, str)
        and _SHA256.fullmatch(sha256)
    ):
        return None
    return Release(version, url, size, sha256.lower())


def _write_cache(release: Release, now: float) -> None:
    payload = {
        "ok_at": now,
        "version": release.version,
        "url": release.url,
        "size": release.size,
        "sha256": release.sha256,
    }
    try:
        atomicfile.write(paths.cache_dir() / CACHE_NAME, json.dumps(payload), make_parent=True)
    except OSError:
        log.debug("could not write the osu! release cache", exc_info=True)


def resolve(fetch: Fetch | None = None, *, now: float | None = None) -> Release:
    """The current stable lazer release; cached an hour, a stale answer when the API fails."""
    now = time.time() if now is None else now
    entry = _read_cache()
    cached = _cached_release(entry)
    if cached is not None and _within(entry.get("ok_at") if entry else None, now, FRESH_SECONDS):
        return cached
    try:
        payload = (fetch or default_fetch)(RELEASES_URL, {"Accept": "application/vnd.github+json"})
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001 - an offline answer must not block an installed game
        if cached is not None:
            log.debug("osu! release lookup failed; using the saved answer", exc_info=True)
            return cached
        raise
    try:
        document = json.loads(payload)
    except (TypeError, ValueError) as exc:
        raise DirectError("osu!: the release answer is not JSON") from exc
    release = parse(document)
    _write_cache(release, now)
    return release


__all__: list[str] = ["Release", "parse", "resolve", "ASSET_NAME", "RELEASES_URL"]
