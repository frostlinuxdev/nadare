# SPDX-License-Identifier: GPL-3.0-or-later
"""#2156: ``nadare notices [--all]`` lists the index feed from the command line."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare import app, notices_cli
from nadare.core import notices
from nadare.core.config import Config

FIXTURE = Path(__file__).parent / "fixtures" / "notices.json"
URL = "https://idx.example/index/notices.json"
#: The fixture's ``below`` values are written for this running version.
RUNNING = "0.1.0b31"


def _document() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class _Fetch:
    """One injected fetch result: a payload, or the exception to raise."""

    def __init__(self, payload: object = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls = 0

    def __call__(self, url: str, timeout: int) -> object:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload


def _config(*backends: str) -> SimpleNamespace:
    return SimpleNamespace(
        active=backends[0] if backends else None,
        profiles={f"game{i}": {"backend": name} for i, name in enumerate(backends)},
    )


def _run(capsys, *, all_notices: bool, fetch: _Fetch, backends=("direct-endfield", "stove-czn")):
    args = SimpleNamespace(command="notices", all=all_notices, quiet=False)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("NADARE_INDEX_BASE", "https://idx.example/index")
        patch.setattr(notices_cli, "__version__", RUNNING)
        code = notices_cli.run(args, _config(*backends), fetch=fetch)
    return code, capsys.readouterr()


# ------------------------------------------------------------------ parsing
def test_an_added_date_is_kept_and_a_bad_one_is_dropped():
    [with_date] = notices.parse(
        {"notices": [{"id": "a", "text": "t", "added": "2026-10-11"}]}, url=URL
    )
    assert with_date.added == "2026-10-11"
    [other_key] = notices.parse(
        {"notices": [{"id": "b", "text": "t", "added_at": "2026-10-12"}]}, url=URL
    )
    assert other_key.added == "2026-10-12"
    [bad] = notices.parse({"notices": [{"id": "c", "text": "t", "added": "yesterday"}]}, url=URL)
    assert bad.added is None


def test_parse_can_keep_more_than_the_banner_limit():
    many = {"notices": [{"id": f"n{i}", "text": "t"} for i in range(12)]}
    assert len(notices.parse(many, url=URL)) == notices.MAX_NOTICES
    assert len(notices.parse(many, url=URL, limit=50)) == 12


# ------------------------------------------------------------------ listing
def test_all_lists_every_notice_with_the_columns(capsys):
    code, captured = _run(capsys, all_notices=True, fetch=_Fetch(_document()))

    assert code == 0
    out = captured.out
    for notice_id in ("endfield-2026-10", "next-2026-11", "wuwa-2026-09",
                      "czn-2026-11", "equal-2026-11"):
        assert notice_id in out
    for column in ("ID", "SEVERITY", "REACHES", "ADDED", "NOTICE"):
        assert column in out
    assert "warn" in out and "block" in out and "info" in out
    assert "below 0.1.0b23" in out          # who it reaches: version
    assert "direct-endfield" in out         # who it reaches: game kinds
    assert "2026-10-11" in out              # the date the index recorded
    assert len([line for line in out.splitlines() if line.strip()]) == 6  # header + 5 rows


def test_all_marks_a_notice_stale_when_its_below_is_at_or_under_the_running_version(capsys):
    _, captured = _run(capsys, all_notices=True, fetch=_Fetch(_document()))

    rows = {line.split()[0]: line for line in captured.out.splitlines() if line.strip()}
    assert "stale" in rows["endfield-2026-10"]       # below 0.1.0b23 < 0.1.0b31
    assert "stale" in rows["equal-2026-11"]          # below 0.1.0b31 == 0.1.0b31
    assert "stale" not in rows["next-2026-11"]       # below 0.1.0b40 > 0.1.0b31
    assert "stale" not in rows["wuwa-2026-09"]       # no version rule
    assert "stale" not in rows["czn-2026-11"]


def test_without_all_only_the_notices_this_install_would_show_are_listed(capsys):
    code, captured = _run(capsys, all_notices=False, fetch=_Fetch(_document()))

    assert code == 0
    out = captured.out
    assert "next-2026-11" in out             # applies to every install
    assert "czn-2026-11" in out              # the stove-czn profile is installed
    assert "endfield-2026-10" not in out     # below 0.1.0b23: stale, this build is newer
    assert "equal-2026-11" not in out
    assert "wuwa-2026-09" not in out         # no direct-wuwa profile here
    assert len([line for line in out.splitlines() if line.strip()]) == 3


def test_a_missing_added_date_is_not_invented(capsys):
    payload = {"notices": [{"id": "plain", "text": "No date recorded."}]}
    _, captured = _run(capsys, all_notices=True, fetch=_Fetch(payload))

    assert "plain" in captured.out
    assert "ADDED" not in captured.out
    assert "2026" not in captured.out


def test_a_long_text_is_shortened_to_one_line(capsys):
    payload = {"notices": [{"id": "long", "text": ("word " * 80).strip(), "severity": "info"}]}
    _, captured = _run(capsys, all_notices=True, fetch=_Fetch(payload))

    rows = [line for line in captured.out.splitlines() if line.strip()]
    assert len(rows) == 2  # header + the one notice
    assert "..." in rows[1] and len(rows[1]) < 160


def test_all_keeps_more_than_ten_notices(capsys):
    payload = {"notices": [{"id": f"n{i:02d}", "text": "text"} for i in range(12)]}
    code, captured = _run(capsys, all_notices=True, fetch=_Fetch(payload))

    assert code == 0
    for i in range(12):
        assert f"n{i:02d}" in captured.out


def test_an_empty_index_prints_a_clear_line(capsys):
    code, captured = _run(capsys, all_notices=True, fetch=_Fetch({"notices": []}))

    assert code == 0
    assert "no notices" in captured.out


def test_a_fetch_failure_exits_non_zero_with_one_line_and_no_traceback(capsys):
    code, captured = _run(capsys, all_notices=True, fetch=_Fetch(error=OSError("network down")))

    assert code != 0
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "could not fetch the notices" in lines[0] and "network down" in lines[0]
    assert "Traceback" not in captured.err + captured.out
    assert captured.out == ""


def test_a_turned_off_index_is_an_error_not_an_empty_list(capsys, monkeypatch):
    monkeypatch.setenv("NADARE_INDEX_BASE", "")
    args = SimpleNamespace(command="notices", all=True, quiet=False)
    assert notices_cli.run(args, _config(), fetch=_Fetch(_document())) == 1
    assert "turned off" in capsys.readouterr().err


# ------------------------------------------------------------------ wiring
def test_the_parser_offers_notices_and_all():
    parser = app.build_parser()
    plain = parser.parse_args(["notices"])
    assert (plain.command, plain.all) == ("notices", False)
    assert parser.parse_args(["notices", "--all"]).all is True
    with pytest.raises(SystemExit):
        parser.parse_args(["notices", "-p", "nope"])  # it does not pick a profile


def test_run_cli_reaches_the_notices_listing(tmp_path, monkeypatch, capsys):
    doc = _document()
    monkeypatch.setenv("NADARE_INDEX_BASE", "https://idx.example/index")
    monkeypatch.setattr(notices, "_default_fetch", lambda url, timeout, headers: (doc, {}))
    path = tmp_path / "config.json"
    config = Config.load(path)
    config.add_profile("endfield", backend="direct-endfield")
    config.add_profile("czn", backend="stove-czn")
    config.save()

    assert app.run_cli(["-c", str(path), "notices", "--all"]) == 0
    out = capsys.readouterr().out
    assert "endfield-2026-10" in out and "stale" in out
    assert "wuwa-2026-09" in out

    assert app.run_cli(["-c", str(path), "notices"]) == 0
    out = capsys.readouterr().out
    assert "czn-2026-11" in out and "endfield-2026-10" not in out


def test_the_notices_command_lives_outside_the_app_module():
    # app.py stays under its size limit (#1601); the command's code is in notices_cli.
    assert notices_cli.run.__module__ == "nadare.notices_cli"
    assert not hasattr(app, "_run_notices")


def test_cli_backoff_reports_failure_without_retry(capsys):
    fetch = _Fetch(error=OSError("offline"))
    for _ in range(2):
        code, captured = _run(capsys, all_notices=True, fetch=fetch)
        assert code == 1 and "could not fetch" in captured.err
        assert not captured.out
    assert notices.load(URL, fetch=fetch) == []
    assert fetch.calls == 1


def test_all_shows_minimum_version_and_package(capsys):
    payload = {"notices": [{"id": "restricted", "text": "Newer builds",
                            "above": "0.1.0b34", "packaging": ["flatpak"],
                            "requires": ["above", "packaging"]}]}
    code, captured = _run(capsys, all_notices=True, fetch=_Fetch(payload))
    assert code == 0
    assert "0.1.0b34 or newer" in captured.out and "flatpak" in captured.out
    assert "all games" not in captured.out and "stale" not in captured.out


# ------------------------------------------------------------------ fixed_in and until
def _rows(capsys, *items: dict) -> list[str]:
    code, out = _run(capsys, all_notices=True, fetch=_Fetch({"notices": list(items)}))
    assert code == 0
    return out.out.splitlines()[1:]


def test_all_shows_fixed_in_and_until_in_reaches(capsys):
    [row] = _rows(
        capsys,
        {"id": "f", "text": "t", "fixed_in": "0.1.0b41", "until": "2027-01-31"},
    )
    assert "fixed in 0.1.0b41" in row and "until 2027-01-31" in row


def test_all_marks_stale_once_fixed_in_is_reached(capsys):
    [row] = _rows(capsys, {"id": "f", "text": "t", "fixed_in": RUNNING})
    assert row.endswith("[stale]")


def test_all_marks_ended_once_until_has_passed(capsys):
    [row] = _rows(capsys, {"id": "f", "text": "t", "until": "2000-01-01"})
    assert row.endswith("[ended]")
