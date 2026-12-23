# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Server maintenance windows read from the publishers' news (#2155).

Each news fetcher hands its items to one small parser here (CZN, Brown Dust 2,
Wuthering Waves, Stella Sora, Mongil). A parser returns a :class:`Maintenance` or ``None``; the item
carries it as ``item["maintenance"]`` (a plain dict) through the news cache.

The window is information only: nothing here blocks or changes a launch. The
rules, so a cached or stale entry can never show maintenance that is over:

* a time counts only with an explicit zone (``UTC``, ``UTC+8``); a notice
  without one gets no end, so no "until";
* a window is dropped at its end instant, whatever any cache says, because the
  check is made against the clock each time the news is read or shown;
* a window without an end lasts until a later notice marks the maintenance
  done, or :data:`NO_END_HOURS` after it started (the notice's publish time);
* a notice the publisher marked done (``(Completed)``, ``Complete``,
  ``has ended``) is kept as ``done`` and only ever hides older notices.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from .i18n import translate

#: How long a window without an announced end is shown after it started.
NO_END_HOURS = 12
_NO_END_MS = NO_END_HOURS * 3600 * 1000
#: An upcoming window is shown this long before it starts.
UPCOMING_HOURS = 24
_UPCOMING_MS = UPCOMING_HOURS * 3600 * 1000
#: WuWa: only a maintenance notice this recent is worth its one article GET.
RECENT_DAYS = 7
RECENT_MS = RECENT_DAYS * 24 * 3600 * 1000

SOURCES = ("czn", "bd2", "wuwa", "stellasora", "mongil")


@dataclass(frozen=True)
class Maintenance:
    """One announced maintenance; times are UTC epoch milliseconds."""

    source: str
    title: str
    posted_ms: int  # the notice's publish time
    start_ms: int  # the announced start, or the publish time when none was parsed
    end_ms: int | None = None
    done: bool = False

    def effective_end(self) -> int:
        return self.end_ms if self.end_ms is not None else self.start_ms + _NO_END_MS

    def ended(self, now_ms: int) -> bool:
        return self.done or now_ms >= self.effective_end()

    def live(self, now_ms: int) -> bool:
        return not self.ended(now_ms) and now_ms >= self.start_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "title": self.title,
            "posted_ms": self.posted_ms,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "done": self.done,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Maintenance | None:
        """Validate a cached dict; anything odd is ``None``, never an exception."""
        if not isinstance(raw, dict) or raw.get("source") not in SOURCES:
            return None
        ints = [raw.get("posted_ms"), raw.get("start_ms")]
        end = raw.get("end_ms")
        if any(type(v) is not int or v <= 0 for v in ints):
            return None
        if end is not None and (type(end) is not int or end <= ints[1]):
            return None
        return cls(
            source=str(raw["source"]),
            title=str(raw.get("title") or "")[:300],
            posted_ms=ints[0],
            start_ms=ints[1],
            end_ms=end,
            done=raw.get("done") is True,
        )


# ---------------------------------------------------------------------------
# choosing and wording
# ---------------------------------------------------------------------------
def windows(items: Iterable[Any]) -> list[Maintenance]:
    out = []
    for item in items or []:
        if isinstance(item, dict):
            window = Maintenance.from_dict(item.get("maintenance"))
            if window is not None:
                out.append(window)
    return out


def current(items: Iterable[Any], now_ms: int) -> Maintenance | None:
    """The window to show at ``now_ms``: a live one, else the next within a day.

    A notice marked done hides every notice of the same game posted before it.
    """
    found = windows(items)
    done_at = max((w.posted_ms for w in found if w.done), default=0)
    shown = [
        w
        for w in found
        if not w.ended(now_ms) and w.posted_ms > done_at and w.start_ms - now_ms <= _UPCOMING_MS
    ]
    live = [w for w in shown if w.live(now_ms)]
    if live:
        return max(live, key=lambda w: w.posted_ms)
    return min(shown, key=lambda w: w.start_ms, default=None)


def next_change(window: Maintenance | None, now_ms: int) -> int | None:
    """When the shown text changes next (start or end), in ms from ``now_ms``."""
    if window is None:
        return None
    for at in (window.start_ms - _UPCOMING_MS, window.start_ms, window.effective_end()):
        if at > now_ms:
            return at - now_ms
    return None


def clock(ms: int, now_ms: int) -> str:
    """Local ``HH:MM``, with the date in front when it is not today."""
    when = datetime.fromtimestamp(ms / 1000).astimezone()
    today = datetime.fromtimestamp(now_ms / 1000).astimezone().date()
    if when.date() == today:
        return when.strftime("%H:%M")
    return f"{when:%b} {when.day} {when:%H:%M}"


def label(window: Maintenance, now_ms: int) -> str:
    """The game page line for ``window``."""
    if window.end_ms is None:
        return translate("Server maintenance announced")
    if window.live(now_ms):
        return translate("Server maintenance (until {time})", time=clock(window.end_ms, now_ms))
    return translate(
        "Server maintenance {start} to {end}",
        start=clock(window.start_ms, now_ms),
        end=clock(window.end_ms, now_ms),
    )


def phrase(window: Maintenance, now_ms: int) -> str:
    """``server maintenance (until HH:MM)`` for an error message (English, like them)."""
    if window.end_ms is None:
        return "server maintenance (announced, no end time given)"
    return f"server maintenance (until {clock(window.end_ms, now_ms)})"


# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------
_ZONE = r"\(?\s*(?P<zone>UTC(?:\s*[+\-\u2212]\s*\d{1,2}(?::?\d{2})?)?)\s*\)?"
_ZONE_RE = re.compile(r"UTC(?:\s*([+\-\u2212])\s*(\d{1,2})(?::?(\d{2}))?)?")


def _zone(text: str) -> timezone | None:
    m = _ZONE_RE.fullmatch(text.strip())
    if not m:
        return None
    if not m.group(1):
        return UTC
    minutes = int(m.group(2)) * 60 + int(m.group(3) or 0)
    if minutes > 14 * 60:
        return None
    return timezone(timedelta(minutes=minutes if m.group(1) == "+" else -minutes))


def _ms(year: int, month: int, day: int, hhmm: str, zone: timezone) -> int | None:
    hour, minute = (int(part) for part in hhmm.split(":"))
    try:
        when = datetime(year, month, day, hour % 24, minute, tzinfo=zone)
    except ValueError:
        return None
    if hour == 24:
        when += timedelta(days=1)
    return int(when.timestamp() * 1000)


def _year_near(posted_ms: int, month: int, day: int) -> int:
    """The year of a ``MM/DD`` date: the one closest to the notice's publish time."""
    posted = datetime.fromtimestamp(posted_ms / 1000, UTC)
    year = posted.year
    try:
        if datetime(year, month, day, tzinfo=UTC) < posted - timedelta(days=180):
            return year + 1
        if datetime(year, month, day, tzinfo=UTC) > posted + timedelta(days=180):
            return year - 1
    except ValueError:
        pass
    return year


def _span(start: int | None, end: int | None) -> tuple[int, int] | None:
    if start is None or end is None:
        return None
    if end <= start:
        end += 24 * 3600 * 1000  # "23:00 ~ 03:00": the end is the next day
    if end - start > 3 * 24 * 3600 * 1000:
        return None  # not a maintenance window; better no "until" than a wrong one
    return start, end


def _window(
    source: str, title: str, posted_ms: int, span: tuple[int, int] | None, done: bool
) -> Maintenance | None:
    if posted_ms <= 0:
        return None
    if span is None:
        return Maintenance(source, title, posted_ms, posted_ms, None, done)
    return Maintenance(source, title, posted_ms, span[0], span[1], done)


def html_text(raw: Any) -> str:
    """Article HTML as one line of plain text (only for finding the schedule)."""
    text = re.sub(r"<[^>]*>", " ", str(raw or ""))
    return " ".join(html.unescape(text).split())


# ---------------------------------------------------------------------------
# Chaos Zero Nightmare (STOVE): "[Maintenance] 12/02 (Wed) Update Maintenance"
# ---------------------------------------------------------------------------
_CZN_DATE = r"(?P<{p}m>\d{{1,2}})/(?P<{p}d>\d{{1,2}})\s*(?:\([A-Za-z]{{3}}\))?\s*"
_CZN_SPAN = re.compile(
    _CZN_DATE.format(p="a")
    + r"(?P<start>\d{1,2}:\d{2})\s*[~\-\u2013\u2014]\s*(?:"
    + _CZN_DATE.format(p="b")
    + r")?(?P<end>\d{1,2}:\d{2})(?P<moved>(?:\s+\d{1,2}:\d{2})*)\s*"
    + _ZONE
)


def parse_czn(title: str, summary: str, posted_ms: int) -> Maintenance | None:
    """A ``[Maintenance]`` notice; ``(Completed)`` in the title marks it done.

    The schedule line reads ``12/02 (Wed) 01:00 ~ 05:00 UTC``. An edited end is
    written after the struck one (``11:30 ~ 12:00 11:40 UTC``): the last time wins.
    The times are joined by ``~`` or a dash. The notice is posted hours ahead, so one
    without a readable start counts for nothing unless it is done (#2828).
    """
    if not title.lower().startswith("[maintenance]"):
        return None
    done = "(completed)" in title.lower()
    span = None
    m = _CZN_SPAN.search(summary or "")
    zone = _zone(m.group("zone")) if m else None
    if m and zone is not None:
        month, day = int(m.group("am")), int(m.group("ad"))
        year = _year_near(posted_ms, month, day)
        end_hhmm = (m.group("moved").split() or [m.group("end")])[-1]
        end_month = int(m.group("bm") or month)
        end_day = int(m.group("bd") or day)
        end_year = year + 1 if end_month < month else year
        span = _span(
            _ms(year, month, day, m.group("start"), zone),
            _ms(end_year, end_month, end_day, end_hhmm, zone),
        )
    if span is None and not done:
        return None  # "live since the publish time" would hide a refused login
    return _window("czn", title, posted_ms, span, done)


# ---------------------------------------------------------------------------
# Brown Dust 2: category "inspection", "December 2 (UTC) Routine Maintenance"
# ---------------------------------------------------------------------------
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_BD2_DATE = (
    r"(?P<{p}mon>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+"
    r"(?P<{p}day>\d{{1,2}})(?:st|nd|rd|th)?,?(?:\s+\d{{4}})?,?\s*(?:\([A-Za-z]{{3}}\))?\s*"
)
_BD2_SPAN = re.compile(
    r"(?:"
    + _BD2_DATE.format(p="a")
    + r")?(?P<start>\d{1,2}:\d{2})\s*[~\-–]\s*(?:"
    + _BD2_DATE.format(p="b")
    + r")?(?P<end>\d{1,2}:\d{2})\s*"
    + _ZONE,
    re.IGNORECASE,
)
_BD2_TITLE_DATE = re.compile(_BD2_DATE.format(p="t"), re.IGNORECASE)
_BD2_DONE = re.compile(r"\bcomplete(?:d)?\b|maintenance has ended", re.IGNORECASE)


def _month(name: str | None) -> int | None:
    return _MONTHS.index(name[:3].lower()) + 1 if name else None


def parse_bd2(title: str, category: str, preview: str, posted_ms: int) -> Maintenance | None:
    """A maintenance notice (category ``inspection``, or the word in the title).

    ``... Update Complete`` or "The maintenance has ended" marks it done. A time
    needs a date, from the span itself or the title (``December 2 (UTC) ...``).
    """
    if str(category).strip().lower() != "inspection" and "maintenance" not in title.lower():
        return None
    done = bool(_BD2_DONE.search(title) or _BD2_DONE.search(preview or ""))
    span = None
    m = _BD2_SPAN.search(preview or "")
    zone = _zone(m.group("zone")) if m else None
    if m and zone is not None:
        t = _BD2_TITLE_DATE.search(title)
        month = _month(m.group("amon")) or _month(t.group("tmon") if t else None)
        day = int(m.group("aday") or (t.group("tday") if t else 0) or 0)
        if month and day:
            year = _year_near(posted_ms, month, day)
            end_month = _month(m.group("bmon")) or month
            end_day = int(m.group("bday") or day)
            end_year = year + 1 if end_month < month else year
            span = _span(
                _ms(year, month, day, m.group("start"), zone),
                _ms(end_year, end_month, end_day, m.group("end"), zone),
            )
    return _window("bd2", title, posted_ms, span, done)


# ---------------------------------------------------------------------------
# Wuthering Waves: "Maintenance Time: 2026-11-12 04:00 - 2026-11-12 11:00 (UTC+8)"
# ---------------------------------------------------------------------------
_WUWA_SPAN = re.compile(
    r"Maintenance Time\s*:?\s*(?P<sd>\d{4}-\d{2}-\d{2})\s+(?P<start>\d{1,2}:\d{2})\s*[~\-–]\s*"
    r"(?:(?P<ed>\d{4}-\d{2}-\d{2})\s+)?(?P<end>\d{1,2}:\d{2})\s*" + _ZONE,
    re.IGNORECASE,
)


def is_wuwa_notice(title: str) -> bool:
    return "maintenance" in title.lower()


def parse_wuwa(title: str, body: str, posted_ms: int) -> Maintenance | None:
    """A maintenance notice; the time is in the article body, not the list.

    Kuro posts the notice days before and never marks it done, so only a notice
    with a parsed window (dropped at its end) counts.
    """
    if not is_wuwa_notice(title):
        return None
    span = None
    m = _WUWA_SPAN.search(html_text(body))
    zone = _zone(m.group("zone")) if m else None
    if m and zone is not None:
        sy, sm, sd = (int(v) for v in m.group("sd").split("-"))
        ey, em, ed = (int(v) for v in (m.group("ed") or m.group("sd")).split("-"))
        span = _span(_ms(sy, sm, sd, m.group("start"), zone), _ms(ey, em, ed, m.group("end"), zone))
    if span is None:
        return None  # posted days ahead: "announced" from the publish time would mislead
    return _window("wuwa", title, posted_ms, span, False)


# ---------------------------------------------------------------------------
# Stella Sora: "starting on Nov. 12, 2026 at 20:00 (UTC-7), with an estimated
# duration of 6 hours"
# ---------------------------------------------------------------------------
_SS_START = re.compile(
    r"starting\s+on\s+(?P<mon>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+"
    r"(?P<day>\d{1,2}),?\s+(?P<year>\d{4}),?\s+at\s+(?P<start>\d{1,2}:\d{2})\s*" + _ZONE,
    re.IGNORECASE,
)
_SS_LENGTH = re.compile(
    r"duration\s+of\s+(?:about\s+)?(?P<hours>\d+(?:\.\d+)?)\s+hours?"
    r"(?:\s+(?:and\s+)?(?P<minutes>\d{1,2})\s+minutes?)?",
    re.IGNORECASE,
)


def parse_stellasora(title: str, kind: str, text: str, posted_ms: int) -> Maintenance | None:
    """A notice (type ``notice``) with "Maintenance" in its title.

    The start needs its zone; the end is the start plus the estimated duration. Yostar posts
    the notice a day or more ahead and never marks it done, so a notice without a parsed start
    counts for nothing (its publish time is not the start). Event posts that say "after
    maintenance" are type ``activity``.
    """
    if str(kind).strip().lower() != "notice" or "maintenance" not in title.lower():
        return None
    flat = html_text(text)
    m = _SS_START.search(flat)
    zone = _zone(m.group("zone")) if m else None
    if posted_ms <= 0 or m is None or zone is None:
        return None
    month = _month(m.group("mon"))
    start = _ms(int(m.group("year")), month or 0, int(m.group("day")), m.group("start"), zone)
    if start is None:
        return None
    end = None
    n = _SS_LENGTH.search(flat)
    if n:
        minutes = round(float(n.group("hours")) * 60) + int(n.group("minutes") or 0)
        span = _span(start, start + minutes * 60 * 1000) if minutes > 0 else None
        end = span[1] if span else None
    return Maintenance("stellasora", title, posted_ms, start, end, False)


# ---------------------------------------------------------------------------
# Mongil: "12/1 (Tue) Maintenance Notice", "[Completed]" added when it is over
# ---------------------------------------------------------------------------
_MONGIL_DONE = re.compile(r"\[\s*complete(?:d)?\s*\]", re.IGNORECASE)


def parse_mongil(title: str, posted_ms: int) -> Maintenance | None:
    """An English forum notice with "Maintenance" in its title.

    The forum list carries no time, so the window has no end: "announced" from the
    publish time, until the same notice gains ``[Completed]`` or :data:`NO_END_HOURS` pass.
    """
    if "maintenance" not in title.lower():
        return None
    return _window("mongil", title, posted_ms, None, bool(_MONGIL_DONE.search(title)))


__all__ = [
    "Maintenance",
    "NO_END_HOURS",
    "RECENT_MS",
    "UPCOMING_HOURS",
    "clock",
    "current",
    "html_text",
    "is_wuwa_notice",
    "label",
    "next_change",
    "parse_bd2",
    "parse_czn",
    "parse_mongil",
    "parse_stellasora",
    "parse_wuwa",
    "phrase",
    "windows",
]
