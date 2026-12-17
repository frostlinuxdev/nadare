# SPDX-License-Identifier: GPL-3.0-or-later
"""``scripts/notice.py``: write and check the index's ``notices.json`` before it is pushed.

A notice is hand-written JSON read by every Nadare build since b21. A mistake there either
drops the notice without a word (bad field, link on another host) or shows it to everyone (a
narrowing filter an old build does not know, without ``requires``). The script catches both.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "notice.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("notice_script", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _doc(*rows: dict) -> dict:
    return {"notices": list(rows)}


def _ok(**over) -> dict:
    row = {"id": "a", "text": "Some text.", "severity": "warn"}
    row.update(over)
    return row


TODAY = date(2026, 12, 15)


def _check(tool, *rows, **kw):
    return tool.check(_doc(*rows), today=TODAY, **kw)


def _errors(found):
    return [m for level, m in found if level == "error"]


def _warnings(found):
    return [m for level, m in found if level == "warning"]


# ------------------------------------------------------------------ check
def test_a_clean_feed_has_no_findings(tool):
    assert _check(tool, _ok(kinds=["direct-nte"], link="https://github.com/x/y")) == []


def test_a_row_every_build_drops_is_an_error_with_its_id(tool):
    found = _errors(_check(tool, _ok(id="bad", severity="urgent")))
    assert len(found) == 1 and "bad" in found[0] and "severity" in found[0]


def test_duplicate_ids_are_an_error(tool):
    found = _errors(_check(tool, _ok(), _ok()))
    assert any("duplicate" in m for m in found)


def test_a_link_on_another_host_is_an_error(tool):
    found = _errors(_check(tool, _ok(link="https://example.com/x")))
    assert any("link" in m for m in found)


def test_text_past_the_limit_is_an_error(tool):
    found = _errors(_check(tool, _ok(text="x" * 300)))
    assert any("280" in m for m in found)


@pytest.mark.parametrize("field,value", [("above", "0.1.0b41"), ("packaging", ["flatpak"])])
def test_a_narrowing_filter_without_requires_is_an_error(tool, field, value):
    found = _errors(_check(tool, _ok(**{field: value})))
    assert any(field in m and "requires" in m for m in found)
    assert _errors(_check(tool, _ok(**{field: value}, requires=[field]))) == []


def test_until_without_requires_is_a_warning_about_older_builds(tool):
    found = _check(tool, _ok(until="2027-01-31"))
    assert _errors(found) == []
    assert any("until" in m for m in _warnings(found))


def test_an_ended_notice_is_a_warning(tool):
    found = _warnings(_check(tool, _ok(until="2026-12-01", requires=["until"])))
    assert any("ended" in m for m in found)


def test_fixed_in_an_old_release_needs_below_for_older_builds(tool):
    found = _errors(_check(tool, _ok(fixed_in="0.1.0b37")))
    assert any("below" in m for m in found)
    assert _errors(_check(tool, _ok(fixed_in="0.1.0b37", below="0.1.0b37"))) == []
    assert _errors(_check(tool, _ok(fixed_in="0.1.0b41"))) == []


def test_a_notice_past_the_current_release_is_a_warning(tool):
    found = _warnings(_check(tool, _ok(below="0.1.0b37"), current="0.1.0b40"))
    assert any("stale" in m for m in found)


def test_more_rows_than_a_build_reads_is_a_warning(tool):
    rows = [_ok(id=f"n{i}") for i in range(11)]
    assert any("10" in m for m in _warnings(_check(tool, *rows)))


# ------------------------------------------------------------------ add / remove
def test_add_writes_a_valid_row_with_the_filters_it_needs(tool, tmp_path):
    feed = tmp_path / "notices.json"
    feed.write_text(json.dumps({"notices": [], "external_tools": {"x": {"enabled": True}}}))
    code = tool.main(
        [
            "add",
            str(feed),
            "--id",
            "nte-voice",
            "--text",
            "NTE voices are silent.",
            "--severity",
            "warn",
            "--kinds",
            "direct-nte",
            "--fixed-in",
            "0.1.0b41",
            "--until",
            "2027-01-31",
            "--packaging",
            "flatpak",
            "--link",
            "https://github.com/frostlinuxdev/nadare/issues/11",
        ],
        today=TODAY,
    )
    assert code == 0
    doc = json.loads(feed.read_text())
    assert doc["external_tools"] == {"x": {"enabled": True}}  # the rest is kept
    [row] = doc["notices"]
    assert row["id"] == "nte-voice" and row["kinds"] == ["direct-nte"]
    assert row["fixed_in"] == "0.1.0b41" and row["added"] == "2026-12-15"
    assert row["requires"] == ["packaging"]  # until stays readable by older builds


def test_add_sets_below_for_an_old_fixed_in(tool, tmp_path):
    feed = tmp_path / "notices.json"
    feed.write_text(json.dumps({"notices": []}))
    assert (
        tool.main(
            ["add", str(feed), "--id", "sp", "--text", "t", "--fixed-in", "0.1.0b37"], today=TODAY
        )
        == 0
    )
    assert json.loads(feed.read_text())["notices"][0]["below"] == "0.1.0b37"


def test_add_refuses_a_bad_row_and_leaves_the_file_alone(tool, tmp_path, capsys):
    feed = tmp_path / "notices.json"
    before = json.dumps({"notices": [_ok()]})
    feed.write_text(before)
    code = tool.main(["add", str(feed), "--id", "a", "--text", "again"], today=TODAY)
    assert code == 1
    assert feed.read_text() == before
    assert "duplicate" in capsys.readouterr().err


def test_remove_drops_one_id(tool, tmp_path):
    feed = tmp_path / "notices.json"
    feed.write_text(json.dumps({"notices": [_ok(id="a"), _ok(id="b")]}))
    assert tool.main(["remove", str(feed), "a"], today=TODAY) == 0
    assert [r["id"] for r in json.loads(feed.read_text())["notices"]] == ["b"]


def test_check_exits_non_zero_on_an_error(tool, tmp_path, capsys):
    feed = tmp_path / "notices.json"
    feed.write_text(json.dumps({"notices": [_ok(severity="urgent")]}))
    assert tool.main(["check", str(feed)], today=TODAY) == 1
    assert "error" in capsys.readouterr().out
