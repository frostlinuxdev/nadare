# SPDX-License-Identifier: GPL-3.0-or-later
"""#2155 phase 2: Stella Sora and Mongil maintenance notices on the game page.

Stella Sora's notice gives a start with a zone and a duration ("starting on Nov. 12, 2026 at
20:00 (UTC-7), with an estimated duration of 6 hours"); its event posts that say "after
maintenance" are not notices. Mongil's forum list has no time, only the title: "12/1 (Tue)
Maintenance Notice" while announced, ``[Completed]`` added when it is over.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from nadare.backends import arknights_news, mongil_news
from nadare.core import maintenance as mt
from nadare.core import news

FIXTURES = Path(__file__).parent / "fixtures" / "maintenance_2155"
HOUR = 3600 * 1000


def _load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def ms(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


SS_TEXT = (
    "Dear Tyrant, Stella Sora is scheduled to undergo maintenance and updates starting on "
    "Dec. 10, 2026 at 20:00 (UTC-7), with an estimated duration of 6 hours."
)


# ---- Stella Sora ----------------------------------------------------------------------------
class TestStellaSora:
    def test_start_and_duration_give_the_window(self):
        w = mt.parse_stellasora(
            "12/10 Version 2.2 Update Maintenance", "notice", SS_TEXT, ms("2026-12-10T08:00:00")
        )
        assert w.source == "stellasora" and not w.done
        assert (w.start_ms, w.end_ms) == (ms("2026-12-11T03:00:00"), ms("2026-12-11T09:00:00"))

    def test_hours_and_minutes(self):
        text = SS_TEXT.replace("6 hours", "5 hours and 30 minutes")
        w = mt.parse_stellasora("Emergency Maintenance", "notice", text, ms("2026-12-10T08:00:00"))
        assert w.end_ms - w.start_ms == 5 * HOUR + 30 * 60 * 1000

    def test_no_duration_gives_a_start_without_an_end(self):
        text = SS_TEXT.split(", with")[0] + "."
        w = mt.parse_stellasora("Update Maintenance", "notice", text, ms("2026-12-10T08:00:00"))
        assert w.start_ms == ms("2026-12-11T03:00:00") and w.end_ms is None

    def test_no_zone_or_no_start_counts_for_nothing(self):
        posted = ms("2026-12-10T08:00:00")
        assert (
            mt.parse_stellasora("Maintenance", "notice", SS_TEXT.replace(" (UTC-7)", ""), posted)
            is None
        )
        assert (
            mt.parse_stellasora("Maintenance", "notice", "Maintenance is coming.", posted) is None
        )

    def test_event_posts_that_mention_maintenance_do_not_count(self):
        assert mt.parse_stellasora("Recruitment soon", "activity", SS_TEXT, 1) is None
        assert mt.parse_stellasora("Version 2.2 Preview", "notice", SS_TEXT, 1) is None

    def test_the_real_feed(self):
        rows = _load("stellasora.json")
        items = arknights_news.fetch_stellasora_news(lambda *a, **k: rows).items
        marked = {i["id"]: i["maintenance"] for i in items if "maintenance" in i}
        assert set(marked) == {"5090", "4884", "4756"}  # not the event post, not the previews
        nov = mt.Maintenance.from_dict(marked["5090"])
        assert (nov.start_ms, nov.end_ms) == (ms("2026-11-13T03:00:00"), ms("2026-11-13T09:00:00"))
        now = ms("2026-11-13T04:00:00")
        assert mt.label(mt.current(items, now), now) == "Server maintenance (until 09:00)"
        assert mt.current(items, ms("2026-11-13T09:00:00")) is None

    def test_arknights_items_are_never_marked(self):
        rows = _load("stellasora.json")
        items = arknights_news.fetch_arknights_news(lambda *a, **k: rows).items
        assert items and not any("maintenance" in i for i in items)

    def test_the_cache_keeps_it(self):
        w = mt.parse_stellasora("Update Maintenance", "notice", SS_TEXT, ms("2026-12-10T08:00:00"))
        assert mt.Maintenance.from_dict(w.to_dict()) == w
        item = news.normalize_item(
            {
                "id": "1",
                "title": "t",
                "url": "https://stellasora.global/news/1",
                "published_at": 1,
                "maintenance": w.to_dict(),
            }
        )
        assert item["maintenance"] == w.to_dict()


# ---- Mongil ---------------------------------------------------------------------------------
class TestMongil:
    def test_an_announced_notice_has_no_end(self):
        posted = ms("2026-12-08T23:30:00")
        w = mt.parse_mongil("12/9 (Wed) Maintenance Notice", posted)
        assert w.source == "mongil" and not w.done and w.end_ms is None
        assert mt.label(mt.current([{"maintenance": w.to_dict()}], posted + HOUR), posted) == (
            "Server maintenance announced"
        )

    def test_completed_is_done(self):
        for title in (
            "12/1 (Tue) Maintenance Notice [Completed]",
            "12/9 (Wed) Emergency Maintenance [Complete]",
        ):
            assert mt.parse_mongil(title, ms("2026-12-08T23:30:00")).done

    def test_other_notices_do_not_count(self):
        posted = ms("2026-12-08T23:30:00")
        assert mt.parse_mongil("11/19 (Thu) Live Patch Notice [Complete]", posted) is None
        assert mt.parse_mongil("11/25 (Wed) Black Friday Notice", posted) is None

    def test_the_real_forum_list(self):
        rows = _load("mongil.json")["articleList"]

        def get(url, **_):
            board = int(url.split("menuSeq=")[1].split("&")[0])
            return {"code": 0, "articleList": rows if board == 2 else []}

        items = mongil_news.fetch_mongil_news(get).items
        marked = [i for i in items if "maintenance" in i]
        assert [i["title"] for i in marked] == ["12/1 (Tue) Maintenance Notice [Completed]"]
        assert marked[0]["maintenance"]["done"] is True
        assert mt.current(items, marked[0]["published_at"] + HOUR) is None

    def test_a_completed_edit_hides_the_announced_one(self):
        early = mt.parse_mongil("12/9 (Wed) Maintenance Notice", ms("2026-12-08T23:30:00"))
        late = mt.parse_mongil(
            "12/9 (Wed) Maintenance Notice [Completed]", ms("2026-12-09T05:00:00")
        )
        items = [{"maintenance": early.to_dict()}, {"maintenance": late.to_dict()}]
        assert mt.current(items, ms("2026-12-09T06:00:00")) is None
