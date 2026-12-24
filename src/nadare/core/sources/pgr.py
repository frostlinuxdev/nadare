# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for Punishing: Gray Raven (global).

Kuro's PGR index sits behind a launcher token. It normally comes from Nadare's published
token index (``catalog/kuro-tokens.json`` in the index repo), so a rotation needs no Nadare
release. ``TOKEN`` is the offline fallback, a shared launcher value rather than an account
secret. The profile's ``kuro_token`` overrides both.

Kuro's launcher 3.2 moved PGR to the bundle index shared with Wuthering Waves' launcher (one
``default`` pack, no token). PGR 7.0.0 was published only there while the token index still
said 4.9.0, so the bundle index is read first and the token index is the fallback. A fallback
plan older than the install is refused by the downgrade check (#1960).
"""

from __future__ import annotations

import dataclasses
import logging
import re

from .. import directdl
from ..gameversion import version_older
from . import Fetch, default_fetch, kuro, overrides, wuwa

log = logging.getLogger(__name__)

TOKEN = "LWdk9D2Ep9mpJmqBZZkcPBU2YNraEWBQ"
EXE = "PGR.exe"
_INDEX = "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/G143/50015_{token}/index.json"
#: Kuro launcher 3.2's global PGR index: one ``default`` bundle of one ``default`` pack.
BUNDLE_INDEX_URL = (
    "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/"
    f"50004_{wuwa.LAUNCHER_APP_KEY}/G143/en/index.json"
)
_BUNDLE = "default"
_HINT = (
    "Kuro may have rotated Punishing: Gray Raven's download token. Update Nadare, or "
    "set the profile's kuro_token (see core/sources/pgr.py for where to find it)."
)


def index_url(token: str = TOKEN) -> str:
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", token or ""):
        raise directdl.DirectError("the Kuro token must be letters and digits only")
    return _INDEX.format(token=token)


def _bundle_size(fetch: Fetch | None) -> int | None:
    """The ``default`` pack's declared ``size`` in the bundle index, or ``None``."""
    index = kuro._json((fetch or default_fetch)(BUNDLE_INDEX_URL, None), "index")
    packs = index.get("resourcePacks")
    pack = packs.get(_BUNDLE) if isinstance(packs, dict) else None
    return kuro.config_size(pack) if isinstance(pack, dict) else None


#: A bundle index Kuro changed in shape surfaces as one of these; treat them like an outage.
_BUNDLE_ERRORS = (directdl.DirectError, KeyError, TypeError, ValueError, AttributeError)


def _bundle_version(fetch: Fetch | None) -> str | None:
    """The version the bundle index names for the ``default`` pack, or ``None``."""
    try:
        index = kuro._json((fetch or default_fetch)(BUNDLE_INDEX_URL, None), "index")
        version = index["resourcePacks"][_BUNDLE]["version"]
    except _BUNDLE_ERRORS:
        return None
    return str(version) if version else None


def _resolve_bundle(
    fetch: Fetch | None, *, predownload: bool, url: str = BUNDLE_INDEX_URL
) -> directdl.Plan | None:
    plan = kuro.resolve_bundle(
        url,
        game_tag="pgr",
        exe=EXE,
        tier=_BUNDLE,
        fetch=fetch,
        predownload=predownload,
    )
    if plan is None or predownload:
        return plan
    if not plan.files:
        # Syncing an empty list would record the new version without changing a file.
        raise directdl.DirectError(f"the PGR {plan.version} file list is empty")
    # The pack's declared size is the sum of its files; keep it for the store and disk checks
    # the way the token index's ``config.size`` is kept (#2081).
    size = sum(f.size for f in plan.files)
    if size <= 0:
        return plan
    return dataclasses.replace(plan, extra={**plan.extra, kuro.INDEX_SIZE_KEY: size})


def resolve_legacy(fetch: Fetch | None = None, token: str | None = None) -> directdl.Plan:
    """The plan from the older token index (launcher 2.x and the first 3.x)."""
    return kuro.resolve_with_tokens(
        game_tag="pgr",
        group="G143",
        prefix="50015",
        builtin=TOKEN,
        token=token,
        exe=EXE,
        fetch=fetch,
        refused_hint=_HINT,
    )


def resolve(fetch: Fetch | None = None, token: str | None = None) -> directdl.Plan:
    source = overrides.lookup("pgr")
    if source and source.reader == "kuro-token":
        legacy = kuro.resolve_game(
            source.url, game_tag="pgr", exe=EXE, fetch=source.fetcher(fetch), refused_hint=_HINT
        )
        assert legacy is not None
        return _guard_version(legacy, fetch)
    if source:
        plan = _resolve_bundle(source.fetcher(fetch), predownload=False, url=source.url)
        assert plan is not None
        return plan
    try:
        plan = _resolve_bundle(fetch, predownload=False)
    except _BUNDLE_ERRORS as exc:
        log.info("pgr: bundle index unavailable (%s); using the token index", exc)
    else:
        assert plan is not None  # only a predownload can be absent
        return plan
    return _guard_version(resolve_legacy(fetch, token), fetch)


def _guard_version(legacy: directdl.Plan, fetch: Fetch | None) -> directdl.Plan:
    offered = _bundle_version(fetch)
    if offered and version_older(legacy.version, offered):
        # PGR has no reader for a folder's own version, so an imported newer folder has no
        # record for the downgrade check (#1960): never offer the older list instead.
        raise directdl.DirectError(
            f"Kuro offers Punishing: Gray Raven {offered}, but its file list could not be read. "
            "Nothing was changed; try again later."
        )
    return legacy


def size_hint(
    fetch: Fetch | None = None,
    token: str | None = None,
    *,
    fallback: int | None = None,
) -> int | None:
    """Live declared size from the bundle index, else the token index, else ``fallback`` (#2081)."""
    try:
        size = _bundle_size(fetch)
    except directdl.DirectError:
        size = None
    if size is not None:
        return size
    try:
        size = kuro.resolve_size(index_url(token or TOKEN), fetch=fetch)
    except directdl.DirectError:
        return fallback
    return size if size is not None else fallback


def resolve_predownload(
    fetch: Fetch | None = None, token: str | None = None
) -> directdl.Plan | None:
    """The next version when Kuro offers a predownload window, else ``None``."""
    source = overrides.lookup("pgr")
    if source:
        if source.reader == "kuro-token":
            return kuro.resolve_game(
                source.url, game_tag="pgr", exe=EXE, fetch=source.fetcher(fetch), predownload=True
            )
        return _resolve_bundle(source.fetcher(fetch), predownload=True, url=source.url)
    try:
        return _resolve_bundle(fetch, predownload=True)
    except _BUNDLE_ERRORS as exc:
        log.info("pgr: bundle index unavailable (%s); using the token index", exc)
    return kuro.resolve_with_tokens(
        game_tag="pgr",
        group="G143",
        prefix="50015",
        builtin=TOKEN,
        token=token,
        exe=EXE,
        fetch=fetch,
        refused_hint=_HINT,
        predownload=True,
    )
