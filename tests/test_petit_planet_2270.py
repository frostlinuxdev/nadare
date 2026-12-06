# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2270: Petit Planet (hyg_global, direct-petit-planet) tests against recorded fixtures."""

from __future__ import annotations

import json
from pathlib import Path

from nadare.backends import direct, hoyo_art, hoyo_news
from nadare.core import artwork, hoyovoices, profilenames
from nadare.core import directkinds as dk
from nadare.core.sources import hoyo

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"
GB = 10**9


def _plan_fetch():
    branches = (FIXTURES / "hoyo_getGameBranches_petit_planet.json").read_bytes()
    build = (FIXTURES / "hoyo_getBuild_petit_planet.json").read_bytes()
    main = json.loads(branches)["data"]["game_branches"][0]["main"]
    routes = {
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
        "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=viiywh5G2H": branches,
        "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
        f"?branch=main&package_id={main['package_id']}&password={main['password']}": build,
    }

    def fetch(url: str, headers=None) -> bytes:
        if url not in routes:
            raise AssertionError(f"unexpected fetch: {url}")
        return routes[url]

    return fetch


def test_petit_planet_default_plan_resolves_game_and_english_voice():
    plan = hoyo.resolve("hyg_global", _plan_fetch())
    assert plan.game_tag == "petit-planet"
    assert plan.version == "1.0.0"
    assert plan.exe == "PetitPlanet.exe"
    assert not plan.files and not plan.archives
    assert [p.name for p in plan.sophon] == [
        "petit-planet-1.0.0",
        "petit-planet-1.0.0-audio-en-us",
    ]


def test_petit_planet_ja_jp_voice_replaces_english_audio_package():
    plan = hoyo.resolve("hyg_global", _plan_fetch(), languages=["ja-jp"])
    assert plan.exe == "PetitPlanet.exe"
    assert [p.name for p in plan.sophon] == [
        "petit-planet-1.0.0",
        "petit-planet-1.0.0-audio-ja-jp",
    ]


def test_petit_planet_catalog_kinds_and_metadata():
    kind = "direct-petit-planet"
    assert kind in dk.CATALOG_KINDS
    assert kind in dk.DIRECT_KINDS
    assert kind in dk.HOYO_KINDS
    assert kind not in dk.HELD_BACK_KINDS
    assert kind not in dk.VERIFIED_KINDS
    assert dk.tier_of(kind) == dk.TIER_EXPERIMENTAL
    assert dk.ART[kind] is None
    assert profilenames.SHORT_NAMES[kind] == "petit-planet"
    assert kind in artwork._PUBLISHER_HOYO
    assert kind in artwork.publisher_art_kinds()
    assert hoyovoices.list_file("petit-planet") == "PetitPlanet_Data/Persistent/audio_lang"


def test_petit_planet_backend_attributes():
    cls = direct.PetitPlanetBackend
    assert cls.kind == "direct-petit-planet"
    assert cls.game_tag == "petit-planet"
    assert cls.display_name == "Petit Planet"
    assert cls.direct_exe == "PetitPlanet.exe"
    assert cls.install_subdir == Path("drive_c/Games/PetitPlanet")
    assert cls.download_size_hint == int(13.9 * GB)
    assert cls.install_size_hint == int(15.2 * GB)
    assert cls.supports_predownload is True
    assert cls.news_source is hoyo_news.fetch_petit_planet_news
    assert cls.art_source is hoyo_art.fetch_petit_planet_art
    assert cls.official_image_hosts == hoyo_news.IMAGE_HOSTS
    assert cls.art_image_hosts == hoyo_art.IMAGE_HOSTS


def test_petit_planet_news_from_recorded_fixture():
    payload = json.loads((FIXTURES / "hoyo_getGameContent_petit_planet.json").read_text())
    seen: list[str] = []

    def get_json(url: str, **kwargs):
        seen.append(url)
        return payload

    result = hoyo_news.fetch_petit_planet_news(get_json)
    assert seen == [
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameContent"
        "?launcher_id=VYTpXlbWo8&game_id=viiywh5G2H&language=en-us"
    ]
    titles = [item["title"] for item in result.items]
    assert titles == ["Petit Planet Official Launch FAQ", "Recommended Devices", "Featured"]
    assert all(item["url"].startswith("https://www.hoyolab.com/") for item in result.items)
    featured = result.items[-1]
    assert featured["image"].startswith("https://launcher-webstatic.hoyoverse.com/")


def test_petit_planet_art_from_recorded_fixture():
    payload = json.loads((FIXTURES / "hoyo_getGames_petit_planet.json").read_text())
    seen: list[str] = []

    def get_json(url: str, **kwargs):
        seen.append(url)
        return payload

    art = hoyo_art.fetch_petit_planet_art(get_json)
    assert seen == [
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGames"
        "?launcher_id=VYTpXlbWo8&language=en-us"
    ]
    assert set(art) == {"hero", "cover"}
    assert art["hero"].startswith("https://launcher-webstatic.hoyoverse.com/")
    assert art["cover"].startswith("https://launcher-webstatic.hoyoverse.com/")
