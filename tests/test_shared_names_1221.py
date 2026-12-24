# SPDX-License-Identifier: GPL-3.0-or-later
"""What a player shares never carries a game name that holds an email or the user name."""

from __future__ import annotations

import argparse
import zipfile
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from nadare import logs_cli
from nadare.core import gamelogs, logview, report, runlog, timeline

MAIL = "orchid@example.com"
RUN = "launch-20261221-101500.log"


def _event(game):
    return timeline.TimelineEvent(
        ts=datetime(2026, 12, 21, tzinfo=UTC), dt_ms=None, seq=1, game=game, run_id=None,
        op="launch", source="nadare", level="info", kind="log", msg="hello",
    )


def _run_log(logs, profile):
    folder = logs / runlog.game_id(profile)
    folder.mkdir(parents=True)
    (folder / RUN).write_text("started\n")
    return folder


@pytest.mark.parametrize("name", ["nte", "wuwa-2", "Blue Archive", "雪"])
def test_an_ordinary_name_is_kept(name):
    assert report.shared_game(name) == name


def test_a_name_with_an_email_becomes_a_stand_in():
    shown = report.shared_game(MAIL)
    assert "orchid" not in shown and "example" not in shown
    # The folder of the same game gets the same stand-in, so a reader can match them.
    assert report.shared_game(runlog.game_id(MAIL)) == shown


def test_a_name_with_the_user_name_becomes_a_stand_in(monkeypatch):
    monkeypatch.setattr(report, "redact_for_share", lambda text, **_kw: text.replace("orchid", "x"))
    assert "orchid" not in report.shared_game("orchid")


def test_timeline_json_hides_the_name_unless_raw():
    assert "orchid" not in _event(MAIL).to_dict(redact=True)["game"]
    assert _event(MAIL).to_dict()["game"] == MAIL
    assert _event("nte").to_dict(redact=True)["game"] == "nte"


def test_the_zip_has_no_readable_name(tmp_path):
    logs = tmp_path / "logs"
    _run_log(logs, MAIL)
    install = tmp_path / "game"
    install.mkdir()
    (install / "Player.log").write_text("x\n")
    (logs / f"{MAIL}-czn-stub.log").write_text("x\n")
    for redact in (True, False):
        dest = tmp_path / f"{redact}.zip"
        logview.diagnostic_bundle(
            [MAIL], logs, dest, profile=MAIL, redact=redact, report_text="ok",
            game_folders={MAIL: (install, None)},
        )
        with zipfile.ZipFile(dest) as zf:
            names = zf.namelist()
        assert any(n.endswith(RUN) for n in names)
        assert any("orchid" in n for n in names) is not redact, names


def test_the_report_heading_has_no_readable_name(tmp_path):
    logs = tmp_path / "logs"
    _run_log(logs, MAIL)
    text = report.build_report(
        {"profiles": {MAIL: {"backend": "wine"}}}, profile_name=MAIL, logs_path=logs,
        doctor_text="ok",
    )
    assert RUN in text
    assert "orchid" not in text


@pytest.mark.parametrize("profile, expected", [("nte", "-nte-"), (MAIL, None), (None, "-all-")])
def test_the_suggested_zip_name(tmp_path, monkeypatch, profile, expected):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logs_cli, "_resolve_scope", lambda *_a: profile)
    monkeypatch.setattr(logs_cli, "_game_folders_map", lambda _c: {})
    args = argparse.Namespace(output=None, no_redact=False)
    config = SimpleNamespace(data={"profiles": {}}, profiles={}, path=None)
    assert logs_cli._run_bundle(args, config, tmp_path / "logs") == 0
    (made,) = tmp_path.glob("*.zip")
    assert "orchid" not in made.name
    if expected:
        assert expected in made.name


@pytest.mark.parametrize(
    "line",
    [
        '{"userName": "Orchid Meadow", "level": 5}',
        "nickname='Orchid Meadow' level=5",
        r"{\"nickName\":\"Orchid Meadow\",\"level\":5}",
    ],
)
def test_a_quoted_name_with_a_space_is_hidden_whole(line):
    out = gamelogs.mask_accounts(line)
    assert "Orchid" not in out and "Meadow" not in out
    assert "level" in out and "5" in out
