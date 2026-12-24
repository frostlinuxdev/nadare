# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Each game's own square icon, as its publisher uploaded it to the App Store.

A cover cut to a square is not an icon: at rail size it is an unreadable piece of a picture.
Nearly every game here also has a phone release, and Apple's public lookup names its icon
without a key or an account. Icons are fetched at run time into the art cache, never shipped.

The lookup always asks about every listed game, so it does not tell which ones are in the
library; only the pictures of the library's own games are then downloaded.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import artwork
from .logging import get_logger
from .news import http_get_json

log = get_logger(__name__)

LOOKUP = "https://itunes.apple.com/lookup"
#: Where the App Store serves icons; osu! has no phone release, so its site's icon is used.
ICON_HOSTS = (*(f"is{n}-ssl.mzstatic.com" for n in range(1, 6)), "osu.ppy.sh")
#: Publishers change icons with big updates; look again after this many seconds.
MAX_AGE = 7 * 24 * 3600


@dataclass(frozen=True)
class App:
    app_id: int
    country: str = "us"


#: Backend kind (``steam-<app id>`` for a Steam game) -> its App Store entry.
APPS: dict[str, App] = {
    "arknights-yostar": App(1464872022),
    "azurpromilia-jp-yostar": App(6787982572, "jp"),
    "direct-aethergazer": App(6445892204),
    "direct-bd2": App(6450099588),
    "direct-bpsr": App(6744962482),
    "direct-dna": App(6744096826),
    "direct-endfield": App(6752642477),
    "direct-genshin": App(1517783697),
    "direct-gfl2": App(6502505286),
    "direct-gfl2-haoplay": App(6499011827, "jp"),
    "direct-hi3": App(1336342304),
    "direct-hsr": App(1599719154),
    "direct-mongil": App(6483252725),
    "direct-nte": App(6754593077),
    "direct-petit-planet": App(6776621908),
    "direct-pgr": App(1571685286),
    "direct-r1999": App(1672933190),
    "direct-silverpalace": App(6758292278),
    "direct-tof": App(1601586278),
    "direct-wuwa": App(6475033368),
    "direct-zzz": App(1606356401),
    "fgo": App(1183802626),
    "hbr-yostar": App(6630372362),
    "launcher-nikke": App(1585915174),
    "steam-3224770": App(6480433538),
    "steam-3557620": App(1571873795),
    "steam-5019180": App(1322399438),
    "stellasora-yostar": App(6738407069),
    "stove-czn": App(6502326151),
}

#: Games whose icon has a fixed address.
FIXED = {"native-osu": "https://osu.ppy.sh/images/favicon/apple-touch-icon.png"}


def key(profile: Mapping[str, Any]) -> str | None:
    """The table key of ``profile``'s game, or ``None`` when no icon is known for it."""
    kind = str(profile.get("backend") or "")
    if kind == "steam":
        app_id = next(
            (profile[k] for k in ("steam_app_id", "app_id", "steam_appid") if profile.get(k)), ""
        )
        kind = f"steam-{app_id}"
    return kind if kind in APPS or kind in FIXED else None


def cached(profile: Mapping[str, Any]) -> Path | None:
    """The icon on disk for ``profile``'s game; never touches the network."""
    kind = key(profile)
    return artwork.cached(kind, "icon") if kind else None


def _due(kind: str) -> bool:
    path = artwork.cached(kind, "icon")
    if path is None:
        return True
    try:
        return time.time() - path.stat().st_mtime > MAX_AGE
    except OSError:
        return True


def _addresses(country: str) -> dict[int, str]:
    ids = ",".join(str(app.app_id) for app in APPS.values() if app.country == country)
    payload = http_get_json(f"{LOOKUP}?id={ids}&country={country}&entity=software")
    results = payload.get("results") if isinstance(payload, dict) else None
    return {
        entry["trackId"]: entry["artworkUrl512"]
        for entry in results or ()
        if isinstance(entry, dict)
        and isinstance(entry.get("trackId"), int)
        and artwork.host_allowed(entry.get("artworkUrl512"), ICON_HOSTS)
    }


def refresh(profiles: Iterable[Mapping[str, Any]]) -> bool:
    """Fetch missing or old icons for ``profiles`` (blocking); ``True`` when a picture changed.

    Any failure keeps what is on disk.
    """
    due = sorted({kind for kind in map(key, profiles) if kind and _due(kind)})
    urls = {kind: FIXED[kind] for kind in due if kind in FIXED}
    for country in sorted({APPS[kind].country for kind in due if kind in APPS}):
        try:
            found = _addresses(country)
        except Exception as exc:  # noqa: BLE001 - offline: the icons on disk stay
            log.debug("icon lookup failed (%s): %s", country, exc)
            continue
        for kind in due:
            app = APPS.get(kind)
            if app is not None and app.country == country and app.app_id in found:
                urls[kind] = found[app.app_id]
    changed = False
    for kind, url in urls.items():
        before = _content(artwork.cached(kind, "icon"))
        path = artwork.download(url, kind, "icon", ICON_HOSTS)
        if path is None:
            continue
        try:
            os.utime(path)  # an unchanged picture was still checked today
        except OSError as exc:
            log.debug("could not mark %s as checked: %s", path, exc)
        changed = changed or _content(path) != before
    return changed


def _content(path: Path | None) -> bytes | None:
    try:
        return path.read_bytes() if path is not None else None
    except OSError:
        return None


__all__ = ["APPS", "FIXED", "ICON_HOSTS", "MAX_AGE", "App", "cached", "key", "refresh"]
