# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Arknights: Endfield launcher art: the background of the current version.

The launcher asks its public proxy for the main background and gets a still image and a video;
only the still is used, and only from the publisher's own image host.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..core.news import http_post_json, https_on
from ..core.sources import endfield

API = "https://launcher.gryphline.com/api/proxy/web/batch_proxy"
IMAGE_HOSTS: tuple[str, ...] = ("gl-utils-public.hg-cdn.com",)
_KIND = "get_main_bg_image"


def _request() -> dict[str, Any]:
    """The launcher's own question, for the same build the download source asks about."""
    query = parse_qs(urlsplit(endfield.API).query)
    build = {key: query[key][0] for key in ("appcode", "channel", "sub_channel")}
    asked = {**build, "language": "en-us", "platform": "Windows", "source": "launcher"}
    return {"seq": "1", "proxy_reqs": [{"kind": _KIND, f"{_KIND}_req": asked}]}


def fetch_endfield_art(post_json: Callable[..., Any] | None = None) -> dict[str, str]:
    """Return ``{"hero": url}``, or ``{}`` when the launcher names no usable image."""
    answer = (post_json or http_post_json)(API, _request())
    rows = answer.get("proxy_rsps") if isinstance(answer, dict) else None
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or row.get("kind") != _KIND:
            continue
        found = row.get(f"{_KIND}_rsp")
        image = found.get("main_bg_image") if isinstance(found, dict) else None
        url = https_on(image.get("url") if isinstance(image, dict) else None, IMAGE_HOSTS)
        if url:
            return {"hero": url}
    return {}
