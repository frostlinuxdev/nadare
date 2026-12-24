# SPDX-License-Identifier: GPL-3.0-or-later
"""The index carries two shapes of art: a portrait card cover and wide key art."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nadare.core import artindex

PORTRAIT = "https://cdn2.unrealengine.com/portrait.jpg"
WIDE = "https://cdn2.unrealengine.com/wide.jpg"
GENSHIN_HOSTS = artindex.ALLOWED_HOSTS["direct-genshin"]
SEED = Path(__file__).resolve().parents[1] / "docs" / "art-index.seed.json"


def _doc(**games):
    return {"schema": 1, "updated": "2026-11-13", "games": games}


def _entry(url, orientation, width, height):
    return {"url": url, "orientation": orientation, "width": width, "height": height}


@pytest.fixture(autouse=True)
def fresh():
    artindex.reset()
    yield
    artindex.reset()


def test_cover_and_wide_are_parsed_into_separate_candidates():
    doc = _doc(
        **{
            "direct-genshin": {
                "cover": [_entry(PORTRAIT, "portrait", 1200, 1600)],
                "wide": [_entry(WIDE, "wide", 2560, 1440)],
            }
        }
    )
    cover = artindex.parse(doc)["direct-genshin"]
    wide = artindex.parse_wide(doc)["direct-genshin"]
    assert [(c.url, c.orientation) for c in cover] == [(PORTRAIT, "portrait")]
    assert [(c.url, c.orientation) for c in wide] == [(WIDE, "wide")]


def test_wide_lookup_waits_and_returns_the_wide_candidates():
    doc = _doc(
        **{
            "direct-genshin": {
                "cover": [_entry(PORTRAIT, "portrait", 1200, 1600)],
                "wide": [_entry(WIDE, "wide", 2560, 1440)],
            }
        }
    )
    artindex.set_loader(lambda: doc)
    assert artindex.lookup("direct-genshin", art="wide", wait=True) == [(WIDE, GENSHIN_HOSTS)]
    assert artindex.lookup("direct-genshin", wait=True) == [(PORTRAIT, GENSHIN_HOSTS)]


def test_a_wide_field_that_is_not_a_list_is_a_broken_document():
    doc = _doc(**{"direct-genshin": {"cover": [], "wide": "not-a-list"}})
    assert artindex.valid_document(doc) is False
    assert artindex.parse(doc) == {} and artindex.parse_wide(doc) == {}


def test_an_unknown_art_kind_is_ignored():
    assert artindex.lookup("direct-genshin", art="square", wait=True) == []


def test_the_seed_has_portrait_covers_and_wide_art_where_the_publisher_has_them():
    doc = json.loads(SEED.read_text(encoding="utf-8"))
    cover = artindex.parse(doc)
    wide = artindex.parse_wide(doc)
    # Steam-backed games publish a proper 2:3 library capsule: the card no longer has to
    # letterbox a cinemascope hero.
    for kind in (
        "direct-wuwa",
        "direct-pgr",
        "direct-gfl2",
        "direct-gfl2-haoplay",
        "direct-zzz",
        "direct-endfield",
        "stellasora-yostar",
        "direct-nte",
    ):
        assert cover[kind][0].orientation == "portrait", kind
        assert cover[kind][0].height > cover[kind][0].width, kind
        assert wide[kind][0].orientation == "wide", kind
        assert wide[kind][0].width > wide[kind][0].height, kind
    # HoYoverse's Epic press art includes a portrait poster for Genshin, HSR and HI3.
    for kind in ("direct-genshin", "direct-hsr", "direct-hi3"):
        assert cover[kind][0].orientation == "portrait", kind
        assert wide[kind][0].orientation == "wide", kind
    # NIKKE's mobile key art is the portrait cover; its PC key art is the wide one.
    assert cover["launcher-nikke"][0].orientation == "portrait"
    assert wide["launcher-nikke"][0].orientation == "wide"
    # The app reads at most four candidates per kind.
    assert all(len(entries) <= artindex.MAX_CANDIDATES for entries in cover.values())
    assert all(len(entries) <= artindex.MAX_CANDIDATES for entries in wide.values())


def test_the_seed_still_has_a_cover_for_every_game():
    doc = json.loads(SEED.read_text(encoding="utf-8"))
    parsed = artindex.parse(doc)
    for kind in doc["games"]:
        assert parsed.get(kind), f"{kind}: no acceptable cover"


@pytest.mark.parametrize("art", ["cover", "wide"])
def test_steam_asset_hosts_are_limited_to_steam_hosted_games(art):
    for kind, hosts in artindex.ALLOWED_HOSTS.items():
        doc = _doc(
            **{
                kind: {
                    art: [
                        _entry(
                            "https://shared.akamai.steamstatic.com/store_item_assets/art.jpg",
                            "wide",
                            1600,
                            640,
                        )
                    ]
                }
            }
        )
        parsed = artindex.parse(doc) if art == "cover" else artindex.parse_wide(doc)
        assert bool(parsed.get(kind)) == ("shared.akamai.steamstatic.com" in hosts)


def test_cover_only_documents_still_answer_without_wide_art():
    doc = _doc(**{"direct-genshin": {"cover": [_entry(PORTRAIT, "portrait", 600, 900)]}})
    artindex.set_loader(lambda: doc)
    assert artindex.valid_document(doc)
    assert artindex.lookup("direct-genshin", art="wide", wait=True) == []
    assert artindex.lookup("direct-genshin", wait=True) == [(PORTRAIT, GENSHIN_HOSTS)]


@pytest.mark.parametrize("kind", ["hbr-yostar", "azurpromilia-jp-yostar"])
def test_the_seed_has_art_for_the_yostar_games_without_a_news_feed(kind):
    # HBR and Azur Promilia have no news feed to borrow a cover from, so without a seed entry
    # their store card stayed on the placeholder (release prep 11-27).
    doc = json.loads(SEED.read_text(encoding="utf-8"))
    cover = artindex.parse(doc)
    wide = artindex.parse_wide(doc)
    assert cover.get(kind), kind
    assert wide.get(kind), kind
    assert wide[kind][0].width > wide[kind][0].height, kind


@pytest.mark.parametrize(
    "kind",
    [
        "azurpromilia-jp-yostar",
        "direct-aethergazer",
        "direct-bd2",
        "direct-mongil",
        "direct-silverpalace",
        "stove-czn",
    ],
)
def test_the_seed_puts_an_upright_picture_on_the_card(kind):
    """The Library's cards are upright: a wide picture loses its sides there."""
    seed = json.loads(SEED.read_text("utf-8"))
    first, *rest = artindex.parse(seed)[kind]
    assert first.orientation == "portrait"
    assert first.height > first.width
    assert rest, "the wide picture stays behind it as the fallback"


def test_arknights_shows_its_launcher_picture_with_the_website_one_behind_it():
    """Versions that do not know the launcher's host skip it and show the second picture."""
    first, second = artindex.parse(json.loads(SEED.read_text("utf-8")))["arknights-yostar"]
    assert first.url.startswith("https://launcher-pkg-ark-en.yo-star.com/")
    assert second.url.startswith("https://webusstatic.yo-star.com/")


@pytest.mark.parametrize(
    ("kind", "poster"),
    [
        ("direct-genshin", "https://act-webstatic.hoyoverse.com/puzzle/hk4e/poster.png"),
        ("direct-hsr", "https://act-webstatic.hoyoverse.com/puzzle/hkrpg/poster.png"),
        ("direct-zzz", "https://act-webstatic.hoyoverse.com/puzzle/zzz/poster.png"),
        ("direct-gfl2-haoplay", "https://res.17996cdn.net/gf2/home/m.webp"),
    ],
)
def test_a_current_poster_comes_from_the_games_own_pages(kind, poster):
    """The store's poster is of an old version, so the index names the game's own one first."""
    store = f"https://{artindex.ALLOWED_HOSTS[kind][0]}/600x900.jpg"
    cover = [_entry(poster, "portrait", 750, 1414), _entry(store, "portrait", 600, 900)]
    other = "direct-hi3" if "unreal" in store else "direct-wuwa"
    parsed = artindex.parse(_doc(**{kind: {"cover": cover}, other: {"cover": cover}}))
    assert [c.url for c in parsed[kind]] == [poster, store]
    assert [c.url for c in parsed[other]] == [store]  # no other game gets that host


@pytest.mark.parametrize(
    "kind",
    ["direct-genshin", "direct-zzz", "direct-gfl2-haoplay", "direct-aethergazer", "stove-czn"],
)
def test_the_seed_has_a_current_upright_cover_first(kind):
    raw = json.loads(SEED.read_text("utf-8"))["games"][kind]["cover"]
    parsed = artindex.parse(json.loads(SEED.read_text("utf-8")))[kind]
    assert parsed[0].orientation == "portrait"
    assert [c.url for c in parsed] == [c["url"] for c in raw]  # nothing in it is skipped
