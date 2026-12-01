# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#1973: pinned news first (Endfield ``sticky``, Kuro ``top``), expired Arknights events hidden."""

from __future__ import annotations

import pytest

from nadare.backends import arknights_news, endfield_news, kuro_news
from nadare.core import news

NOW = 1_800_000_000_000
DAY = 86_400_000


def _item(item_id, published, **extra):
    row = {
        "id": item_id,
        "title": f"t{item_id}",
        "url": f"https://x/{item_id}",
        "published_at": published,
    }
    row.update(extra)
    return row


# --------------------------------------------------------------------------- core
def test_normalize_item_keeps_pinned_and_expiry() -> None:
    item = news.normalize_item(_item("1", 5, pinned=True, expires_at=NOW))
    assert item["pinned"] is True
    assert item["expires_at"] == NOW
    plain = news.normalize_item(_item("2", 5))
    assert plain["pinned"] is False
    assert plain["expires_at"] == 0


@pytest.mark.parametrize("value", [1, "true", "1", "yes", [1]])
def test_only_a_real_true_pins(value) -> None:
    assert news.normalize_item(_item("1", 5, pinned=value))["pinned"] is False


@pytest.mark.parametrize("value", ["soon", None, -5, True, 1.5e30])
def test_a_bad_expiry_means_never(value) -> None:
    assert news.normalize_item(_item("1", 5, expires_at=value))["expires_at"] == 0


def test_fetch_puts_pinned_first_and_keeps_order_otherwise(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(news, "cache_path", lambda key: tmp_path / f"{key}.json")
    rows = [_item("a", 30), _item("b", 20, pinned=True), _item("c", 10), _item("d", 5, pinned=True)]
    got = news.fetch(lambda: news.NewsResult(items=rows), key="pin", now_ms=NOW)
    assert [i["id"] for i in got.items] == ["b", "d", "a", "c"]


def test_fetch_hides_expired_items_and_keeps_live_ones(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(news, "cache_path", lambda key: tmp_path / f"{key}.json")
    rows = [
        _item("gone", 30, expires_at=NOW - 1),
        _item("edge", 25, expires_at=NOW),
        _item("live", 20, expires_at=NOW + DAY),
        _item("never", 10),
    ]
    got = news.fetch(lambda: news.NewsResult(items=rows), key="exp", now_ms=NOW)
    assert [i["id"] for i in got.items] == ["live", "never"]


def test_an_item_cached_while_live_is_hidden_once_it_expires(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(news, "cache_path", lambda key: tmp_path / f"{key}.json")
    rows = [_item("ev", 30, expires_at=NOW + 1000), _item("keep", 10)]
    first = news.fetch(lambda: news.NewsResult(items=rows), key="c", ttl=900, now_ms=NOW)
    assert [i["id"] for i in first.items] == ["ev", "keep"]

    def offline():
        raise OSError("down")

    # Served from the still-fresh cache, and from the stale cache when offline.
    fresh = news.fetch(offline, key="c", ttl=900, now_ms=NOW + 2000)
    assert [i["id"] for i in fresh.items] == ["keep"]
    stale = news.fetch(offline, key="c", ttl=900, now_ms=NOW + 10 * DAY)
    assert stale.stale and [i["id"] for i in stale.items] == ["keep"]


# --------------------------------------------------------------------------- Arknights
def _ak_row(item_id, published, **extra):
    row = {"id": item_id, "title": f"Event {item_id}", "publishTime": published, "type": "event"}
    row.update(extra)
    return row


def _ak(rows):
    payload = {"code": 0, "message": "ok", "data": {"count": len(rows), "rows": rows}}
    return arknights_news.fetch_arknights_news(get_json=lambda url, **_: payload)


def test_arknights_offline_time_becomes_the_expiry() -> None:
    got = {
        i["id"]: i
        for i in _ak(
            [
                _ak_row(1, NOW - DAY, offlineTime=NOW + DAY),
                _ak_row(2, NOW - DAY, offlineTime=0),
                _ak_row(3, NOW - DAY),
            ]
        ).items
    }
    assert got["1"]["expires_at"] == NOW + DAY
    assert got["2"]["expires_at"] == 0  # 0 = never, as the feed sends it
    assert got["3"]["expires_at"] == 0


def test_arknights_offline_time_in_seconds_is_read_as_seconds() -> None:
    (item,) = _ak([_ak_row(1, NOW - DAY, offlineTime=(NOW + DAY) // 1000)]).items
    assert item["expires_at"] == NOW + DAY


def test_arknights_expired_events_do_not_use_up_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(arknights_news.time, "time", lambda: NOW / 1000)
    cap = arknights_news.MAX_ITEMS
    expired = [_ak_row(100 + n, NOW - n, offlineTime=NOW - DAY) for n in range(cap)]
    live = [_ak_row(500 + n, NOW - DAY - n) for n in range(3)]
    got = _ak(expired + live).items
    assert [i["id"] for i in got] == ["500", "501", "502"]


# --------------------------------------------------------------------------- Endfield
def test_endfield_sticky_rows_come_first_and_survive_the_cap() -> None:
    cap = endfield_news.MAX_ITEMS

    def row(cid, day, sticky=False):
        return {
            "cid": cid,
            "title": f"n{cid}",
            "displayTime": 1_790_000_000 + day * 86_400,
            "sticky": sticky,
        }

    rows = [row(str(1000 + n), 100 + n) for n in range(cap)] + [row("9", 1, sticky=True)]
    payload = {"code": 0, "data": {"list": rows}}

    def get(url, **_):
        return payload

    got = endfield_news.fetch_endfield_news(get_json=get).items
    assert got[0]["id"] == "9" and got[0]["pinned"] is True
    assert all(i["pinned"] is False for i in got[1:])
    assert len(got) == cap


def test_endfield_only_a_real_true_is_sticky() -> None:
    rows = [{"cid": "1", "title": "a", "displayTime": 1_790_000_000, "sticky": "true"}]
    got = endfield_news.fetch_endfield_news(
        get_json=lambda url, **_: {"code": 0, "data": {"list": rows}}
    ).items
    assert got[0]["pinned"] is False


# --------------------------------------------------------------------------- Kuro
def _kuro(rows):
    routes = {
        kuro_news.WUWA_LIST: rows,
        kuro_news.WUWA_MAIN: {"articleType": [], "pcTopPicture": {}},
    }
    return kuro_news.fetch_wuwa_news(get_json=lambda url, **_: routes[url]).items


def _art(aid, start, top=0):
    return {
        "articleId": aid,
        "articleTitle": f"a{aid}",
        "articleType": 1,
        "startTime": start,
        "top": top,
    }


def test_kuro_top_rows_come_first_and_survive_the_cap() -> None:
    cap = kuro_news.MAX_ITEMS
    rows = [_art(1000 + n, f"2026-10-{n % 28 + 1:02d} 10:00:00") for n in range(cap + 5)]
    rows.append(_art(7, "2024-05-23 10:00:00", top=1))
    got = _kuro(rows)
    assert got[0]["id"] == "7" and got[0]["pinned"] is True
    assert len(got) == cap


@pytest.mark.parametrize("top", [0, "1", True, 2, None])
def test_kuro_only_top_1_pins(top) -> None:
    (item,) = _kuro([_art(1, "2026-10-01 10:00:00", top=top)])
    assert item["pinned"] is False


# --------------------------------------------------------------------------- hero
def test_a_pinned_item_does_not_take_the_hero_from_the_newest() -> None:
    items = [
        _item("old-pinned", 1, pinned=True, image="https://x/p.png"),
        _item("new", 30, image="https://x/n.png", category="News"),
    ]
    assert news._hero_index(items, ()) == 1
    assert news._hero_index(items, ("News",)) == 1


def test_a_pinned_item_is_still_the_hero_when_it_is_the_only_one_with_art() -> None:
    items = [_item("p", 1, pinned=True, image="https://x/p.png"), _item("n", 30)]
    assert news._hero_index(items, ()) == 0
