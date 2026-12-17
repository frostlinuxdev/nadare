# SPDX-License-Identifier: GPL-3.0-or-later
"""Notice fields ``fixed_in`` (the release that fixes it) and ``until`` (an end date).

``fixed_in`` hides a notice from builds at or past that release, the way ``below`` does, and
lets the banner and the game page offer the update. ``until`` ends a notice on a date, so a
forgotten one cannot stay up for weeks. Both are filters: ``requires`` may name them.
"""

from __future__ import annotations

from datetime import date

import pytest

from nadare.core import notices

URL = "https://idx.example/index/notices.json"


def _one(**over):
    raw = {"id": "n1", "text": "NTE voices are silent.", "severity": "warn"}
    raw.update(over)
    found = notices.parse({"notices": [raw]}, url=URL)
    return found[0] if found else None


# ------------------------------------------------------------------ fixed_in
def test_fixed_in_is_read():
    assert _one(fixed_in="0.1.0b41").fixed_in == "0.1.0b41"
    assert _one().fixed_in is None


@pytest.mark.parametrize("bad", ["soon", 41, ["0.1.0b41"]])
def test_a_bad_fixed_in_drops_the_notice(bad):
    assert _one(fixed_in=bad) is None


def test_fixed_in_hides_the_notice_from_the_fixed_release_on():
    item = _one(fixed_in="0.1.0b41")
    assert notices.applies(item, "0.1.0b40", (), packaging="")
    assert not notices.applies(item, "0.1.0b41", (), packaging="")
    assert not notices.applies(item, "0.2.0", (), packaging="")


def test_fixed_in_and_below_both_hold():
    item = _one(fixed_in="0.1.0b41", below="0.1.0b39")
    assert notices.applies(item, "0.1.0b38", (), packaging="")
    assert not notices.applies(item, "0.1.0b40", (), packaging="")


def test_update_fixes_compares_the_offered_release_with_fixed_in():
    item = _one(fixed_in="0.1.0b41")
    assert notices.update_fixes(item, "0.1.0b41")
    assert notices.update_fixes(item, "0.1.0b42")
    assert not notices.update_fixes(item, "0.1.0b40")
    assert not notices.update_fixes(item, None)
    assert not notices.update_fixes(_one(), "0.1.0b41")


# ------------------------------------------------------------------ until
def test_until_is_read_as_a_date():
    assert _one(until="2026-12-31").until == "2026-12-31"
    assert _one().until is None


@pytest.mark.parametrize("bad", ["next week", "2026-13-01", 20261231])
def test_a_bad_until_drops_the_notice(bad):
    assert _one(until=bad) is None


def test_until_ends_the_notice_after_that_day():
    item = _one(until="2026-12-31")
    assert notices.applies(item, "0.1.0", (), packaging="", today=date(2026, 12, 30))
    assert notices.applies(item, "0.1.0", (), packaging="", today=date(2026, 12, 31))
    assert not notices.applies(item, "0.1.0", (), packaging="", today=date(2027, 1, 1))


def test_until_uses_todays_date_by_default(monkeypatch):
    class _Today(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)

    monkeypatch.setattr(notices, "date", _Today)
    assert not notices.applies(_one(until="2026-12-31"), "0.1.0", (), packaging="")


def test_for_kind_and_pick_drop_an_ended_notice(monkeypatch):
    class _Today(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)

    monkeypatch.setattr(notices, "date", _Today)
    item = _one(until="2026-12-31", kinds=["direct-nte"])
    assert notices.for_kind([item], "0.1.0", "direct-nte") == []
    assert notices.pick([item], "0.1.0", ("direct-nte",), dismissed=()) is None


# ------------------------------------------------------------------ requires
@pytest.mark.parametrize("name", ["fixed_in", "until"])
def test_requires_may_name_the_new_filters(name):
    assert name in notices.SUPPORTED_FILTERS
    assert _one(requires=[name], until="2026-12-31", fixed_in="0.1.0b41") is not None
