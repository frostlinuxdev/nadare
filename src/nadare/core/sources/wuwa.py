# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for Wuthering Waves.

Kuro's launcher 3.0 reads a bundle index (``resourcePacks`` and ``bundles``): a resource
quality (SD, HD or UHD) is the shared ``common`` pack plus one tier pack. Nadare asks that index
first, with the profile's ``wuwa_quality`` (HD by default), with or without a ``kuro_token``.
Only when that fails can HD fall back to the older single-list index, whose launcher token
normally comes from Nadare's published token index; the built-in value is the offline fallback
and the profile's ``kuro_token`` overrides both. The older index can lag behind (it said 3.7.1
while 3.8.0 was out, #1960), so a token never pins it.
"""

from __future__ import annotations

from .. import directdl
from . import Fetch, kuro, overrides

BUILTIN_TOKEN = "obOHXFrFanqsaIEOmuKroCcbZkQRBC7c"
INDEX_URL = (
    "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/G153/"
    f"50004_{BUILTIN_TOKEN}/index.json"
)
#: Bundle-index key read by the launcher (a shared launcher value, like the token above,
#: not an account secret).
LAUNCHER_APP_KEY = "P7xcUZnEr1AXIGON25E6KjpOgTlVrg6e"
BUNDLE_INDEX_URL = (
    "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/"
    f"50004_{LAUNCHER_APP_KEY}/G153/official/index.json"
)
EXE = "Wuthering Waves.exe"
QUALITIES = ("sd", "hd", "uhd")
DEFAULT_QUALITY = "hd"


def quality_of(value: object) -> str:
    """The resource quality a profile asks for; anything unknown means the default (HD)."""
    text = str(value or "").strip().lower()
    return text if text in QUALITIES else DEFAULT_QUALITY


_HINT = (
    "Kuro may have changed Wuthering Waves' download index. Try again later, or update Nadare."
)


def resolve_legacy(
    fetch: Fetch | None = None, token: str | None = None, *, predownload: bool = False
) -> directdl.Plan | None:
    """The older single-list index (HD only), with the profile, published or built-in token."""
    return kuro.resolve_with_tokens(
        game_tag="wuwa",
        group="G153",
        prefix="50004",
        builtin=BUILTIN_TOKEN,
        token=token,
        exe=EXE,
        fetch=fetch,
        refused_hint=_HINT,
        predownload=predownload,
    )


def _resolve(fetch: Fetch | None, token: str | None, tier: str, *, predownload: bool):
    source = overrides.lookup("wuwa")
    if source and source.reader == "kuro-token" and tier == DEFAULT_QUALITY:
        return kuro.resolve_game(
            source.url, game_tag="wuwa", exe=EXE, fetch=source.fetcher(fetch),
            refused_hint=_HINT, predownload=predownload,
        )
    if source and source.reader == "kuro-bundle":
        return kuro.resolve_bundle(
            source.url, game_tag="wuwa", exe=EXE, tier=tier, fetch=source.fetcher(fetch),
            refused_hint=_HINT, predownload=predownload,
        )
    try:
        return kuro.resolve_bundle(
            BUNDLE_INDEX_URL,
            game_tag="wuwa",
            exe=EXE,
            tier=tier,
            fetch=fetch,
            refused_hint=_HINT,
            predownload=predownload,
        )
    except directdl.DirectError:
        if tier != DEFAULT_QUALITY:
            raise  # the older index has HD only: never hand out a different quality silently
    return resolve_legacy(fetch, token, predownload=predownload)


def resolve(
    fetch: Fetch | None = None, token: str | None = None, quality: str = DEFAULT_QUALITY
) -> directdl.Plan:
    return _resolve(fetch, token, quality_of(quality), predownload=False)


def resolve_predownload(
    fetch: Fetch | None = None, token: str | None = None, quality: str = DEFAULT_QUALITY
) -> directdl.Plan | None:
    """The next version when Kuro offers a predownload window, else ``None``."""
    return _resolve(fetch, token, quality_of(quality), predownload=True)
