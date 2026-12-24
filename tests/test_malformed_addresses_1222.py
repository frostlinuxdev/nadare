# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""One malformed address in publisher data never takes the usable data down with it."""

from __future__ import annotations

import json

import pytest

from nadare.backends import arknights_news
from nadare.backends.czn import news as czn_news
from nadare.core import archivepins, endfield_shim, news, vcredist, webview2, yostar
from nadare.core.sources import silverpalace

BAD = ["https://[bad/x", "https://host.example:abc/x", "https://host.example:99999/x"]


def _rows(**bad):
    good = {"id": 1, "title": "Good", "publishTime": 2}
    return {"code": 0, "data": {"rows": [good, {"id": 2, "title": "Odd", "publishTime": 1, **bad}]}}


@pytest.mark.parametrize("field", ["link", "smallImage", "bigImage", "thumbnail"])
@pytest.mark.parametrize("url", ["https://[bad/x", "https://{host}:abc/x", "https://{host}:99999/x"])
def test_a_news_feed_survives_one_malformed_address(field, url):
    host = arknights_news.LINK_HOSTS[0] if field == "link" else arknights_news.IMAGE_HOST
    payload = _rows(**{field: url.replace("{host}", host)})

    items = arknights_news.fetch_arknights_news(lambda *_a, **_k: payload).items

    assert [item["title"] for item in items] == ["Good", "Odd"]
    assert items[1]["image"] is None
    assert items[1]["url"] == arknights_news.ARTICLE_URL.format(id="2")


@pytest.mark.parametrize("url", BAD)
def test_the_shared_news_check_refuses_it(url):
    assert news.https_on(url, ("host.example",)) is None
    assert czn_news.image_url(url.replace("host.example", czn_news.IMAGE_HOST)) is None


def _manifest(base: str, backup: str = "") -> yostar.Manifest:
    return yostar.Manifest(
        game_tag="StellaSora_EN",
        version="7",
        base_url=base,
        generated_at="",
        files=(yostar.ManifestFile("a.bin", 1, yostar.crc64(b"a")),),
        source="",
        backup_base_url=backup,
    )


@pytest.mark.parametrize("url", ["https://[bad/x", "https://b.yo-star.com:abc/x"])
def test_a_malformed_backup_address_is_ignored(url):
    plan = yostar.to_plan(_manifest("https://a.yo-star.com/game", url))
    assert plan.files and all(not file.mirrors for file in plan.files)


@pytest.mark.parametrize("url", ["https://[bad/x", "https://a.yo-star.com:abc/x"])
def test_a_malformed_main_address_is_refused_with_a_reason(url):
    with pytest.raises(yostar.ManifestRefused):
        yostar.to_plan(_manifest(url))


def test_an_absurd_date_costs_only_that_date():
    item = {"id": "1", "title": "Odd", "url": "https://host.example/x"}
    raw = json.loads('{"published_at": 1e999}')
    assert news.normalize_item({**item, **raw})["published_at"] == 0


def test_an_absurd_cache_time_is_an_old_cache():
    assert news._is_fresh(json.loads('{"fetched_at": 1e999}'), 60, 1_000_000) is False


def test_an_absurd_number_in_one_row_keeps_the_other_rows():
    huge = json.loads("1e999")
    payload = _rows(publishTime=huge)
    items = arknights_news.fetch_arknights_news(lambda *_a, **_k: payload).items
    assert [item["title"] for item in items] == ["Good", "Odd"]

    row = {
        "channel_seq": czn_news.CHANNEL_SEQ,
        "board_seq": next(iter(czn_news.BOARDS)),
        "user_info": {"channel_grade_code": czn_news.OFFICIAL_GRADE},
        "article_id": 5,
        "title": "Odd",
    }
    assert czn_news._article({**row, "create_datetime": huge})["published_at"] == 0
    assert czn_news._article({**row, "board_seq": huge}) is None


@pytest.mark.parametrize("module", [vcredist, webview2])
@pytest.mark.parametrize("url", ["https://[bad/x.exe", "https://download.microsoft.com:abc/x.exe"])
def test_a_malformed_runtime_address_falls_back_to_the_built_in_one(module, url, monkeypatch):
    monkeypatch.setattr(module, "_index_document", lambda: {"url": url, "sha256": ["a" * 64]})
    assert module.index_source() == ""


@pytest.mark.parametrize("url", ["https://[bad/x", "https://host.example:abc/x"])
def test_the_address_checks_answer_no_instead_of_failing(url):
    assert archivepins.is_safe_pin_url(url) is False
    assert endfield_shim.installer_host_allowed(url) is False
    assert silverpalace.installer_host_allowed(url) is False
