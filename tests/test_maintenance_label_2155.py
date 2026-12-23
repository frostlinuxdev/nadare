# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811 - tests take the fixtures imported below as arguments
"""Server maintenance read from the publishers' news: CZN, Brown Dust 2, WuWa (#2155).

The game page shows "Server maintenance (until HH:MM)" while a window is live, and a CZN
sign-in or launch that fails inside one says so instead of guessing at the login. The
line is information only. A window is dropped at its end instant whatever the news cache
holds; a notice without a time zone gets no "until"; a notice without an end is shown
for 12 hours at most, or until the publisher marks it done.

The fixtures are public news items from the three publishers, cut to the fields read.
The notices written in this file (no fixture) stand for the before-maintenance wording,
which the saved items no longer show: CZN and Brown Dust 2 rewrite a notice when the
maintenance is over.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _czn_test_helpers import (  # noqa: F401 - pytest fixtures, found by name
    SENTINEL,
    _auth_runner,
    _cred_backend,
    _reset_czn_process_state,
    fake_keyring,
    make_backend_context,
)

from nadare.backends import bd2_news, kuro_news
from nadare.backends.czn import backend as czn_backend
from nadare.backends.czn import news as czn_news
from nadare.backends.czn.backend_parts.auth import RESTORE_KEYRING_UNREADABLE
from nadare.core import maintenance as mt
from nadare.core import news
from nadare.core.backends import BackendError

FIXTURES = Path(__file__).parent / "fixtures" / "maintenance_2155"


def _load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def ms(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


HOUR = 3600 * 1000


@pytest.fixture(autouse=True)
def utc_clock(monkeypatch):
    """Local time is UTC here, so the HH:MM in the text is predictable."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


# ---- notices written for the tests (the before-maintenance wording) -------------
CZN_LIVE = {
    "title": "[Maintenance] 12/09 (Wed) Update Maintenance",
    "summary": "Hello. We will be carrying out maintenance. "
    "■ Maintenance Schedule - 12/09 (Wed) 01:00 ~ 05:00 UTC ■ Details - Update",
    "posted": ms("2026-12-08T09:00:00"),
}
CZN_NO_ZONE = {
    "title": "[Maintenance] 12/09 (Wed) Emergency Maintenance",
    "summary": "■ Maintenance Schedule - 12/09 (Wed) 01:00 ~ 05:00",
    "posted": ms("2026-12-09T00:30:00"),
}
CZN_DASH = {
    "title": "[Maintenance] 12/23 (Wed) Update Maintenance",
    "summary": "Please find more details below. "
    "■ Maintenance Schedule - 12/23 (Wed) 00:00 \u2013 05:00 UTC ■ Details - Rate-Up Rescue",
    "posted": ms("2026-12-22T05:00:03"),
}
BD2_LIVE = {
    "id": "9001",
    "subject": "📢December 9 (UTC) Routine Maintenance and Update",
    "category": "inspection",
    "contentPreview": "Full Burst RPG —BrownDust2.Maintenance time: 23:00 ~ 03:00 (UTC). "
    "The game will be unavailable during the maintenance.",
    "publishedAt": "2026-12-09T12:00:00.000Z",
}


# =================================================================================
# parsers
# =================================================================================
class TestCzn:
    def test_a_completed_notice_is_done_and_never_shown(self):
        maint = [a for a in _load("czn.json")["articles"] if a["title"].startswith("[Maintenance]")]
        assert maint and all("(Completed)" in a["title"] for a in maint)
        for raw in maint:
            window = mt.parse_czn(raw["title"], raw["summary"], raw["create_datetime"])
            assert window is not None and window.done
            assert mt.current([{"maintenance": window.to_dict()}], raw["create_datetime"]) is None

    def test_a_patch_notice_is_not_maintenance(self):
        patch = next(a for a in _load("czn.json")["articles"] if "Patch" in a["title"])
        assert mt.parse_czn(patch["title"], patch["summary"], patch["create_datetime"]) is None

    def test_live_window_until_its_end(self):
        w = mt.parse_czn(CZN_LIVE["title"], CZN_LIVE["summary"], CZN_LIVE["posted"])
        assert (w.start_ms, w.end_ms) == (ms("2026-12-09T01:00:00"), ms("2026-12-09T05:00:00"))
        items = [{"maintenance": w.to_dict()}]
        now = ms("2026-12-09T03:00:00")
        assert mt.label(mt.current(items, now), now) == "Server maintenance (until 05:00)"
        assert mt.current(items, ms("2026-12-09T05:00:00")) is None  # gone at the end instant

    def test_an_edited_end_uses_the_last_time(self):
        w = mt.parse_czn(
            CZN_LIVE["title"],
            "■ Maintenance Schedule - 12/09 (Wed) 01:00 ~ 05:00 05:40 UTC",
            CZN_LIVE["posted"],
        )
        assert w.end_ms == ms("2026-12-09T05:40:00")

    @pytest.mark.parametrize("dash", ["~", "-", "\u2013", "\u2014"])
    def test_every_dash_between_the_times_is_read(self, dash):
        """#2828: the 12/23 notice used an en dash where earlier ones used ``~``."""
        w = mt.parse_czn(
            CZN_DASH["title"], CZN_DASH["summary"].replace("\u2013", dash), CZN_DASH["posted"]
        )
        assert (w.start_ms, w.end_ms) == (ms("2026-12-23T00:00:00"), ms("2026-12-23T05:00:00"))
        assert not w.live(CZN_DASH["posted"] + HOUR)  # announced, not started
        assert w.live(ms("2026-12-23T00:00:00"))

    def test_a_notice_without_a_readable_start_is_not_a_window(self):
        """#2828: it is posted hours ahead, so its publish time is not the start."""
        for summary in (CZN_NO_ZONE["summary"], "Maintenance is planned.", ""):
            assert mt.parse_czn(CZN_NO_ZONE["title"], summary, CZN_NO_ZONE["posted"]) is None

    def test_a_done_notice_without_a_time_still_hides_older_ones(self):
        old = mt.parse_czn(CZN_LIVE["title"], CZN_LIVE["summary"], CZN_LIVE["posted"])
        done = mt.parse_czn(CZN_LIVE["title"] + " (Completed)", "", CZN_LIVE["posted"] + HOUR)
        assert done is not None and done.done
        items = [{"maintenance": w.to_dict()} for w in (old, done)]
        assert mt.current(items, ms("2026-12-09T03:00:00")) is None

    def test_the_fetcher_puts_the_window_on_the_item(self):
        raw = dict(_load("czn.json")["articles"][0])
        raw.update(title=CZN_LIVE["title"], summary=CZN_LIVE["summary"])
        raw["create_datetime"] = CZN_LIVE["posted"]

        def get_json(url, **_):
            board = int(url.split("/BOARD/")[1].split("/")[0])
            rows = [raw] if board == raw["board_seq"] else []
            return {"code": 0, "value": {"list": rows}}

        items = czn_news.fetch_czn_news(get_json).items
        assert mt.Maintenance.from_dict(items[0]["maintenance"]).end_ms == ms("2026-12-09T05:00:00")


class TestBrownDust2:
    def test_the_complete_notice_is_done(self):
        row = next(r for r in _load("bd2.json")["items"] if r["category"] == "inspection")
        posted = ms(row["publishedAt"][:19])
        w = mt.parse_bd2(row["subject"], row["category"], row["contentPreview"], posted)
        assert w is not None and w.done

    def test_another_notice_is_not_maintenance(self):
        row = next(r for r in _load("bd2.json")["items"] if r["category"] != "inspection")
        assert mt.parse_bd2(row["subject"], row["category"], row["contentPreview"], 1) is None

    def test_a_window_over_midnight_takes_its_date_from_the_title(self):
        posted = ms("2026-12-09T12:00:00")
        w = mt.parse_bd2(BD2_LIVE["subject"], "inspection", BD2_LIVE["contentPreview"], posted)
        assert (w.start_ms, w.end_ms) == (ms("2026-12-09T23:00:00"), ms("2026-12-10T03:00:00"))
        now = ms("2026-12-10T01:00:00")
        assert mt.label(mt.current([{"maintenance": w.to_dict()}], now), now) == (
            "Server maintenance (until 03:00)"
        )

    def test_a_later_complete_notice_hides_the_earlier_one(self):
        rows = [BD2_LIVE] + [r for r in _load("bd2.json")["items"] if r["category"] == "inspection"]
        # The Complete notice is posted after the earlier one; move it to the same night.
        rows[1] = dict(rows[1], publishedAt="2026-12-10T02:30:00.000Z")
        items = bd2_news.fetch_bd2_news(lambda *a, **k: {"items": rows}).items
        assert mt.current(items, ms("2026-12-10T01:00:00")) is None  # Complete posted later
        assert mt.current(items, ms("2026-12-10T02:00:00")) is None
        alone = [i for i in items if "Complete" not in i["title"]]
        assert mt.current(alone, ms("2026-12-10T02:00:00")) is not None


class TestWuwa:
    def test_the_article_body_gives_the_window(self):
        art = _load("wuwa-article-5705.json")
        posted = ms("2026-11-07T08:00:00")
        w = mt.parse_wuwa(art["articleTitle"], art["articleContent"], posted)
        assert (w.start_ms, w.end_ms) == (ms("2026-11-11T20:00:00"), ms("2026-11-12T03:00:00"))
        now = ms("2026-11-11T22:00:00")
        assert mt.label(mt.current([{"maintenance": w.to_dict()}], now), now) == (
            "Server maintenance (until Nov 12 03:00)"
        )

    def test_an_upcoming_window_shows_from_and_to_a_day_ahead(self):
        art = _load("wuwa-article-5705.json")
        w = mt.parse_wuwa(art["articleTitle"], art["articleContent"], ms("2026-11-07T08:00:00"))
        items = [{"maintenance": w.to_dict()}]
        assert mt.current(items, ms("2026-11-10T12:00:00")) is None  # days ahead: not yet
        now = ms("2026-11-11T12:00:00")
        assert mt.label(mt.current(items, now), now) == "Server maintenance 20:00 to Nov 12 03:00"

    def test_a_body_without_a_time_gives_nothing(self):
        assert mt.parse_wuwa("Version 3.8 Update Maintenance Notice", "<p>soon</p>", 1) is None

    def _menu(self, posted: str) -> list[dict]:
        menu = _load("wuwa-menu.json")
        for row in menu:
            if row["articleId"] == 5705:
                row["startTime"] = posted
        return menu

    def _get(self, menu, article, calls):
        def get_json(url, **kwargs):
            calls.append((url, kwargs))
            if url == kuro_news.WUWA_LIST:
                return menu
            if url == kuro_news.WUWA_MAIN:
                return {}
            if url == kuro_news.WUWA_ARTICLE_JSON.format(id=5705):
                if isinstance(article, Exception):
                    raise article
                return article
            raise AssertionError(url)

        return get_json

    def test_one_article_get_for_a_recent_notice(self):
        calls: list = []
        art = _load("wuwa-article-5705.json")
        menu = self._menu("2026-11-07 16:00:00")  # UTC+8 publish time
        items = kuro_news.fetch_wuwa_news(
            self._get(menu, art, calls), now_ms=ms("2026-11-11T22:00:00")
        ).items
        article_calls = [c for c in calls if "/article/" in c[0]]
        assert len(article_calls) == 1
        assert 0 < article_calls[0][1]["timeout"] <= kuro_news.ARTICLE_TIMEOUT
        notice = next(i for i in items if i["id"] == "5705")
        assert mt.Maintenance.from_dict(notice["maintenance"]).end_ms == ms("2026-11-12T03:00:00")

    def test_no_article_get_for_an_old_notice(self):
        calls: list = []
        menu = self._menu("2026-11-07 16:00:00")
        kuro_news.fetch_wuwa_news(
            self._get(menu, {}, calls), now_ms=ms("2026-11-07T08:00:00") + 8 * 24 * HOUR
        )
        assert not [c for c in calls if "/article/" in c[0]]

    def test_a_failed_article_get_keeps_the_news(self):
        calls: list = []
        menu = self._menu("2026-11-07 16:00:00")
        result = kuro_news.fetch_wuwa_news(
            self._get(menu, news.NewsError("timed out"), calls),
            now_ms=ms("2026-11-11T22:00:00"),
        )
        assert {i["id"] for i in result.items} >= {"5705", "5783"}
        assert all("maintenance" not in i for i in result.items)

    def test_pgr_makes_no_article_get(self):
        calls: list = []

        def get_json(url, **kwargs):
            calls.append(url)
            if url == kuro_news.PGR_LIST:
                return [
                    {
                        "articleId": 9,
                        "articleTitle": "Update Maintenance Notice",
                        "startTime": "2026-11-07 16:00:00",
                    }
                ]
            return {}

        kuro_news.fetch_pgr_news(get_json)
        assert calls == [kuro_news.PGR_MAIN, kuro_news.PGR_LIST]


# =================================================================================
# the news cache never keeps a window past its end
# =================================================================================
def _czn_item() -> dict:
    w = mt.parse_czn(CZN_LIVE["title"], CZN_LIVE["summary"], CZN_LIVE["posted"])
    return {
        "id": "1",
        "title": CZN_LIVE["title"],
        "url": "https://example.test/1",
        "published_at": CZN_LIVE["posted"],
        "maintenance": w.to_dict(),
    }


class TestCache:
    def test_normalize_item_keeps_a_valid_window_and_drops_junk(self):
        assert news.normalize_item(_czn_item())["maintenance"] == _czn_item()["maintenance"]
        junk = dict(_czn_item(), maintenance={"source": "czn", "start_ms": "soon"})
        assert "maintenance" not in news.normalize_item(junk)

    def test_a_fresh_cache_read_after_the_end_has_no_window(self, monkeypatch):
        end = ms("2026-12-09T05:00:00")
        clock = {"now": end - 5 * 60 * 1000}
        monkeypatch.setattr(news.time, "time", lambda: clock["now"] / 1000)
        first = news.fetch(lambda: [_czn_item()], key="stove-czn")
        assert "maintenance" in first.items[0]
        clock["now"] = end
        calls: list = []
        again = news.fetch(lambda: calls.append(1) or [], key="stove-czn")
        assert calls == []  # the 15-minute cache answered
        assert "maintenance" not in again.items[0]
        assert mt.current(again.items, end) is None

    def test_a_stale_cache_offline_has_no_window_after_the_end(self):
        end = ms("2026-12-09T05:00:00")
        news.fetch(lambda: [_czn_item()], key="stove-czn", now_ms=end - HOUR)

        def offline():
            raise OSError("offline")

        stale = news.fetch(offline, key="stove-czn", now_ms=end + HOUR)
        assert stale.stale and "maintenance" not in stale.items[0]


# =================================================================================
# CZN error text (#2090 / #2091 messages kept outside a window)
# =================================================================================


def _live_window_in_cache(end_in_ms: int = HOUR) -> int:
    now = int(time.time() * 1000)
    w = mt.Maintenance("czn", "[Maintenance] test", now - HOUR, now - HOUR, now + end_in_ms)
    item = dict(_czn_item(), maintenance=w.to_dict())
    news.write_cache("stove-czn", news.NewsResult(items=[item]))
    return now + end_in_ms


def _restored(make_backend_context, tmp_path, monkeypatch, code: int):
    seeded = _cred_backend(make_backend_context, tmp_path, remember=True)
    seeded._save_credential(SENTINEL, "42")
    czn_backend._reset_process_state()
    backend = _cred_backend(make_backend_context, tmp_path, remember=True)
    monkeypatch.setattr(backend, "_run_module", _auth_runner([], None, code=code))
    assert backend.restore() is False
    return backend


def _login_error(backend) -> str:
    with pytest.raises(BackendError) as info:
        backend._raise_login_required()
    return str(info.value)


class TestCznErrors:
    @pytest.mark.parametrize("code", [2, 3, 7])
    def test_a_failed_refresh_in_a_window_says_maintenance_until(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch, code
    ):
        end = _live_window_in_cache()
        backend = _restored(make_backend_context, tmp_path, monkeypatch, code)
        msg = _login_error(backend)
        assert f"server maintenance (until {mt.clock(end, end - HOUR)})" in msg
        assert "log in" not in msg.lower()

    def test_a_rejected_game_session_in_a_window_says_maintenance(
        self, make_backend_context, tmp_path, fake_keyring
    ):
        _live_window_in_cache()
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        with pytest.raises(BackendError) as info:
            backend._fail("launch", 7)
        assert "server maintenance (until " in str(info.value)

    def test_outside_a_window_the_messages_are_unchanged(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        backend = _restored(make_backend_context, tmp_path, monkeypatch, 7)
        assert _login_error(backend) == czn_backend.AUTH_EXIT_MESSAGES[7]
        backend = _restored(make_backend_context, tmp_path, monkeypatch, 3)
        assert "expired or was used elsewhere" in _login_error(backend)

    def test_an_ended_window_in_the_cache_changes_nothing(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _live_window_in_cache(end_in_ms=-1000)
        backend = _restored(make_backend_context, tmp_path, monkeypatch, 7)
        assert _login_error(backend) == czn_backend.AUTH_EXIT_MESSAGES[7]

    def test_a_refused_login_before_an_announced_window_asks_for_a_login(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        """#2828: the notice is out, the servers are still open and the saved login is dead."""
        now = int(time.time() * 1000)
        start = datetime.fromtimestamp(now / 1000 + 6 * 3600, UTC)
        end = datetime.fromtimestamp(now / 1000 + 11 * 3600, UTC)
        span = f"{start:%m/%d (%a) %H:%M} \u2013 {end:%m/%d (%a) %H:%M} UTC"
        w = mt.parse_czn(CZN_DASH["title"], f"Maintenance Schedule - {span}", now - HOUR)
        item = dict(_czn_item(), maintenance=w.to_dict() if w else None)
        news.write_cache("stove-czn", news.NewsResult(items=[item]))
        backend = _restored(make_backend_context, tmp_path, monkeypatch, 3)
        assert "expired or was used elsewhere" in _login_error(backend)

    def test_no_network_and_the_keyring_keep_their_text(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _live_window_in_cache()
        backend = _restored(make_backend_context, tmp_path, monkeypatch, 4)
        assert "no internet connection" in _login_error(backend)
        backend._restore_code = RESTORE_KEYRING_UNREADABLE
        assert "keyring" in _login_error(backend).lower()


# =================================================================================
# game page
# =================================================================================
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture
def view(qapp):
    from nadare.gui.game_view import GameView

    page = GameView()
    page.set_profile("g", {"backend": "stove-czn", "title": "CZN"})
    yield page
    page.deleteLater()
    qapp.processEvents()


class TestGamePage:
    def _items(self, end_in_ms: int):
        now = int(time.time() * 1000)
        w = mt.Maintenance("czn", "[Maintenance] test", now - HOUR, now - HOUR, now + end_in_ms)
        return [dict(_czn_item(), maintenance=w.to_dict())], now + end_in_ms

    def test_a_live_window_shows_until_and_launch_is_untouched(self, view):
        items, end = self._items(HOUR)
        launch_before = view.primary.isEnabled()
        view.set_news(news.NewsResult(items=items, available=True))
        assert not view.maintenance_pill.isHidden()
        assert view.maintenance_pill.text() == (
            f"Server maintenance (until {mt.clock(end, end - HOUR)})"
        )
        assert view.primary.isEnabled() == launch_before
        assert view._maintenance_timer.isActive()

    def test_the_line_goes_at_the_end(self, view):
        items, end = self._items(HOUR)
        view.set_news(news.NewsResult(items=items, available=True))
        view._refresh_maintenance(now_ms=end)
        assert view.maintenance_pill.isHidden()

    def test_no_window_no_line_and_a_new_game_clears_it(self, view):
        items, _ = self._items(HOUR)
        view.set_news(news.NewsResult(items=items, available=True))
        view.set_profile("h", {"backend": "direct-bd2", "title": "BD2"})
        assert view.maintenance_pill.isHidden()
        view.set_news(news.NewsResult(items=[dict(_czn_item(), maintenance=None)]))
        assert view.maintenance_pill.isHidden()
