# SPDX-License-Identifier: GPL-3.0-or-later
"""#2510: nadare logs CLI command (timeline, list, bundle, path, json, filters, broken pipe)."""

from __future__ import annotations

import json
import os
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nadare import app as app_mod
from nadare.core import runlog
from nadare.core.config import Config


def _make_cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    cfg_path = tmp_path / "config.json"
    cfg = Config.load(cfg_path)
    cfg.add_profile("nte", backend="direct-nte", title="Neverness to Everness")
    cfg.add_profile("wuwa", backend="direct-wuwa", title="Wuthering Waves")
    cfg.save()
    monkeypatch.setattr(app_mod.paths, "logs_dir", lambda: logs)
    monkeypatch.setenv("HOME", "/home/alice")
    monkeypatch.setenv("USER", "alice")

    home = "/home/alice"
    now = datetime.now(UTC)

    # Older run (2 days ago).
    with runlog.RunLog(
        "nte", "install", logs_dir=logs, now=now - timedelta(days=2), run_id="111aaa"
    ) as rl1:
        rl1.write_line("[step] Old install step")
        rl1.finish(outcome="ok", exit_code=0)

    # Recent failed launch (5 min ago) with home path + wine error.
    with runlog.RunLog(
        "nte", "launch", logs_dir=logs, now=now - timedelta(minutes=5), run_id="222bbb"
    ) as rl2:
        rl2.write_line(f"[step] Starting from {home}/Games/NTE")
        rl2.write_line("[log] info:  DXVK: v2.7")
        rl2.write_line("error: Unhandled page fault in UnityPlayer.dll")
        rl2.finish(outcome="failed", exit_code=139, signal_name="SIGSEGV")

    (logs / "nadare.log").write_text(
        f"{now.strftime('%Y-%m-%dT%H:%M:%S.000Z')} INFO    nadare.gui: started\n",
        encoding="utf-8",
    )
    return logs, cfg_path


def test_logs_is_listed_in_main_help_next_to_doctor_and_report() -> None:
    help_text = app_mod.build_parser().format_help()
    before_adv, _sep, _after = help_text.partition("Advanced:")
    assert "logs" in app_mod.KEEP_COMMANDS
    assert "logs" in before_adv
    assert app_mod.KEEP_COMMANDS.index("report") + 1 == app_mod.KEEP_COMMANDS.index("logs")


def test_logs_timeline_json_redaction_and_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _logs, cfg_path = _make_cli_env(tmp_path, monkeypatch)
    home = os.path.expanduser("~")

    # Default JSON output is redacted.
    rc = app_mod.run_cli(["--config", str(cfg_path), "logs", "timeline", "-p", "nte", "--json"])
    assert rc == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    records = [json.loads(ln) for ln in lines]
    assert records
    assert all(home not in rec["msg"] for rec in records)
    assert any("UnityPlayer.dll" in rec["msg"] for rec in records)

    # --raw keeps home path unredacted.
    rc = app_mod.run_cli(
        ["--config", str(cfg_path), "logs", "timeline", "-p", "nte", "--json", "--raw"]
    )
    assert rc == 0
    raw_records = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any(home in rec["msg"] for rec in raw_records)

    # Filter by --run 111aaa alone returns only the older run.
    rc = app_mod.run_cli(
        ["--config", str(cfg_path), "logs", "timeline", "-p", "nte", "--run", "111aaa", "--json"]
    )
    assert rc == 0
    only_old = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert only_old and all(rec["run_id"] == "111aaa" for rec in only_old)

    # Filter by --since 1h alone excludes the 2-day-old run while keeping the 5-min-old run.
    rc = app_mod.run_cli(
        ["--config", str(cfg_path), "logs", "timeline", "-p", "nte", "--since", "1h", "--json"]
    )
    assert rc == 0
    recent_only = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert recent_only and all(rec["run_id"] != "111aaa" for rec in recent_only)

    # Combined filters: --level error --source wine --run 222bbb --since 1h.
    rc = app_mod.run_cli(
        [
            "--config",
            str(cfg_path),
            "logs",
            "timeline",
            "-p",
            "nte",
            "--level",
            "error",
            "--source",
            "wine",
            "--run",
            "222bbb",
            "--since",
            "1h",
            "--json",
        ]
    )
    assert rc == 0
    filtered = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(filtered) >= 1
    assert all(rec["level"] == "error" for rec in filtered)
    assert all(rec["run_id"] == "222bbb" for rec in filtered)
    assert not any("Old install step" in rec["msg"] for rec in filtered)


def test_logs_list_bundle_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    logs, cfg_path = _make_cli_env(tmp_path, monkeypatch)

    # list --json
    rc = app_mod.run_cli(["--config", str(cfg_path), "logs", "list", "-p", "nte", "--json"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 2
    assert {r["run_id"] for r in listed} == {"111aaa", "222bbb"}

    # path (game and app)
    rc = app_mod.run_cli(["--config", str(cfg_path), "logs", "path", "-p", "nte"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(logs / "nte")

    rc = app_mod.run_cli(["--config", str(cfg_path), "logs", "path", "--app"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(logs)

    # bundle
    out_zip = tmp_path / "cli-diag.zip"
    rc = app_mod.run_cli(
        ["--config", str(cfg_path), "logs", "bundle", "-p", "nte", "-o", str(out_zip)]
    )
    assert rc == 0
    assert str(out_zip) in capsys.readouterr().out
    assert out_zip.is_file()
    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
        assert {"README.txt", "report.txt", "timeline.txt", "raw/nadare.log"} <= names


def test_logs_timeline_handles_broken_pipe_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    _logs, cfg_path = _make_cli_env(tmp_path, monkeypatch)

    def broken_print(*_a, **_k):
        raise BrokenPipeError("broken pipe")

    monkeypatch.setattr(builtins, "print", broken_print)
    rc = app_mod.run_cli(["--config", str(cfg_path), "logs", "timeline", "-p", "nte"])
    assert rc == 0


@pytest.mark.parametrize("spec", ["99999999999d", "9999999d", "99999999999999999999s"])
def test_since_further_back_than_any_date_is_refused(spec):
    from nadare import logs_cli

    with pytest.raises(ValueError, match="invalid --since value"):
        logs_cli.parse_since(spec)
