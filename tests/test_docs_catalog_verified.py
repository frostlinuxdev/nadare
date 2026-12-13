# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Keep the catalog's Verified list in sync with ``directkinds``."""

from __future__ import annotations

from pathlib import Path

from nadare.core import storecatalog
from nadare.core.directkinds import VERIFIED_KINDS, tier_of

REPO = Path(__file__).resolve().parents[1]


def test_every_verified_kind_is_named_in_the_catalog_docs() -> None:
    titles = {kind: title for kind, title, *_ in storecatalog._catalog_rows()}
    unknown = VERIFIED_KINDS - titles.keys()
    assert not unknown, f"VERIFIED_KINDS has kinds without a display title: {unknown}"

    catalog = (REPO / "docs" / "CATALOG.md").read_text(encoding="utf-8")
    verified = next(line for line in catalog.splitlines() if line.startswith("| **Verified**"))
    listed = verified.split("|")[3].strip(" .").split(", ")
    assert sorted(listed) == sorted(titles[kind] for kind in VERIFIED_KINDS)


def test_newly_played_games_are_verified_in_store_and_wizard():
    from nadare.gui.add_game import _catalog

    store = {kind: tier for kind, _, _, tier in storecatalog._catalog_rows()}
    wizard = {row.kind: row.badge for row in _catalog()}
    for kind in (
        "direct-silverpalace", "direct-r1999", "native-osu", "direct-dna",
        "direct-petit-planet", "arknights-yostar", "azurpromilia-jp-yostar",
        "stove-czn", "stellasora-yostar",
    ):
        assert tier_of(kind) == store[kind] == wizard[kind] == "Verified", kind


def test_unverified_games_remain_experimental():
    catalog = (REPO / "docs" / "CATALOG.md").read_text(encoding="utf-8")
    row = next(line for line in catalog.splitlines() if line.startswith("| **Experimental**"))
    for kind in ("hbr-yostar", "direct-tof", "direct-bpsr", "direct-snowbreak", "direct-strinova"):
        assert tier_of(kind) == "Experimental", kind
        assert f"`{kind}`" in row
