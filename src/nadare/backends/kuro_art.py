# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Kuro launcher art: the background of the current version of WuWa and PGR.

The launcher's public files name it in two steps: the game's ``index.json`` holds the code of
the current background, and that background's ``en.json`` holds the still image
(``firstFrameImage``) shown before its video. The index that also lists the game's files comes
first: it changes with each version. The older launcher's index can stay on an earlier
version's background, so it is only the fallback. Only plain https URLs on the publisher's
image hosts are accepted.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from ..core.news import NewsError, http_get_json, https_on
from ..core.sources import pgr, wuwa

BASE = "https://prod-alicdn-gamestarter.kurogame.com/launcher/"
IMAGE_HOSTS: tuple[str, ...] = (
    "hw-pcdownload-qcloud.aki-game.net",
    "zspms-alicdn-gamestarter.kurogame.net",
    "zspms-txcdn-gamestarter.pgr-game.com",
)
_CODE = re.compile(r"[A-Za-z0-9_-]{1,80}")


def _image(index_url: str, pages: str, get: Callable[..., Any]) -> str:
    """The still image the index at ``index_url`` leads to, or ``""``."""
    index = get(index_url)
    config = index.get("config") if isinstance(index, dict) else None
    holder = config if isinstance(config, dict) else index
    codes = holder.get("functionCode") if isinstance(holder, dict) else None
    code = codes.get("background") if isinstance(codes, dict) else None
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        raise NewsError("bad Kuro launcher index")
    page = get(f"{pages}background/{code}/en.json")
    image = page.get("firstFrameImage") if isinstance(page, dict) else None
    return https_on(image, IMAGE_HOSTS) or ""


def fetch_art(
    bundle_index: str, channel: str, game: str, get_json: Callable[..., Any] | None = None
) -> dict[str, str]:
    """Return ``{"hero": url}`` for ``game``, or ``{}`` when no usable image is named.

    Raises :class:`NewsError` when neither index names a background.
    """
    get = get_json or http_get_json
    try:
        url = _image(bundle_index, bundle_index.removesuffix("index.json"), get)
    except NewsError:
        url = ""
    if not url:
        old = f"{BASE}launcher/{channel}/{game}/index.json"
        url = _image(old, f"{BASE}{channel}/{game}/", get)
    return {"hero": url} if url else {}


def fetch_wuwa_art(get_json: Callable[..., Any] | None = None) -> dict[str, str]:
    channel = f"50004_{wuwa.BUILTIN_TOKEN}"
    return fetch_art(wuwa.BUNDLE_INDEX_URL, channel, "G153", get_json)


def fetch_pgr_art(get_json: Callable[..., Any] | None = None) -> dict[str, str]:
    return fetch_art(pgr.BUNDLE_INDEX_URL, f"50015_{pgr.TOKEN}", "G143", get_json)
