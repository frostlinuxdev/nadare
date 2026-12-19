# SPDX-License-Identifier: GPL-3.0-or-later
"""#2516: Logs dialog facelift — core parsing/collapsing/filtering and GUI checks."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from nadare.core import logfmt, logview, runlog
from nadare.gui.logs_dialog import LogsDialog


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _make_log(
    tmp_path: Path,
    rel: str,
    text: str,
    mtime: float | None = None,
) -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.lstrip("\n"), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# ---- core/logfmt: summarize_run --------------------------------------------------------------


def test_summarize_running_vs_interrupted_by_mtime_and_lock(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 8, 43, 0)
    recent_ts = (now - timedelta(seconds=30)).timestamp()
    stale_ts = (now - timedelta(minutes=5)).timestamp()

    body = (
        "===== 2026-12-15T08:41:40 update (nte) | nadare 0.1.0b40 =====\n"
        "+   0.6s [progress] download: 1 MiB / 47 GiB\n"
        "+  90.9s [progress] download: 4.2 GiB / 47 GiB\n"
    )
    p_recent = _make_log(tmp_path, "nte/update-20261215-084140.log", body, recent_ts)
    lf_recent = logview.LogFile(p_recent, "nte · update", "nte", "update", len(body), recent_ts)
    s_run = logfmt.summarize_run(lf_recent, body, now=now)
    assert s_run.status == "running"
    assert s_run.operation_label == "Update"
    assert s_run.when_text == "Today 08:41"
    assert "so far" in s_run.duration_text
    assert "4.2 GiB / 47 GiB" in s_run.note

    p_stale = _make_log(tmp_path, "nte/update-20261215-083500.log", body, stale_ts)
    lf_stale = logview.LogFile(p_stale, "nte · update", "nte", "update", len(body), stale_ts)
    s_int = logfmt.summarize_run(lf_stale, body, now=now)
    assert s_int.status == "interrupted"

    # Explicit lock overrides the mtime heuristic (ready for #2504).
    assert logfmt.summarize_run(lf_stale, body, now=now, is_locked=True).status == "running"
    assert logfmt.summarize_run(lf_recent, body, now=now, is_locked=False).status == "interrupted"


def test_summarize_failed_finished_cancelled_and_background(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 10, 0, 0)

    failed_body = (
        "===== 2026-12-15T08:40:44 update (nte) | nadare 0.1.0b40 =====\n"
        "+   0.7s error: Not enough disk space on /mnt/games: need 47 GiB, 46 GiB free\n"
        "+   0.7s [end] failed: Not enough disk space on /mnt/games: "
        "need 47 GiB, 46 GiB free after 2s\n"
    )
    p_fail = _make_log(tmp_path, "nte/update-20261215-084044.log", failed_body, now.timestamp())
    lf_fail = logview.LogFile(
        p_fail, "nte · update", "nte", "update", len(failed_body), now.timestamp()
    )
    s_fail = logfmt.summarize_run(lf_fail, failed_body, now=now)
    assert s_fail.status == "failed"
    assert "Not enough disk space" in s_fail.failure_reason
    assert s_fail.duration_text == "2 s"

    ok_body = (
        "===== 2026-12-12T12:29:31 launch (nte) | nadare 0.1.0b39 =====\n"
        "+3620.4s [end] exit=0 after 1h0m20s\n"
    )
    p_ok = _make_log(tmp_path, "nte/launch-20261212-122931.log", ok_body, now.timestamp())
    lf_ok = logview.LogFile(p_ok, "nte · launch", "nte", "launch", len(ok_body), now.timestamp())
    s_ok = logfmt.summarize_run(lf_ok, ok_body, now=now)
    assert s_ok.status == "ok"
    assert "12 Dec 12:29" in s_ok.when_text
    assert "1 h" in s_ok.duration_text

    cancel_body = (
        "===== 2026-12-15T08:42:00 update (nte) | nadare 0.1.0b40 =====\n"
        "+   4.1s [end] cancelled by user after 4s\n"
    )
    lf_cancel = logview.LogFile(
        p_ok, "nte · update", "nte", "update", len(cancel_body), now.timestamp()
    )
    s_cancel = logfmt.summarize_run(lf_cancel, cancel_body, now=now)
    assert s_cancel.status == "cancelled"

    bg_body = (
        "===== 2026-12-15T08:40:38 status (nte) | nadare 0.1.0b40 =====\n"
        "[end] exit=0 after 0s\n\n"
        "===== 2026-12-15T08:41:38 news (nte) | nadare 0.1.0b40 =====\n"
        "[end] exit=0 after 0s\n"
    )
    lf_bg = logview.LogFile(
        tmp_path / "nte/background.log",
        "nte · background",
        "nte",
        "background",
        len(bg_body),
        now.timestamp(),
    )
    s_bg = logfmt.summarize_run(lf_bg, bg_body, now=now)
    assert s_bg.status == "ok"
    assert s_bg.operation_label == "Background checks"
    assert "2" in s_bg.note


# ---- core/logfmt: parsing, nadare.log window merge, filtering, collapsing --------------------


def test_parse_clock_times_and_merge_nadare_log_in_window() -> None:
    run_text = (
        "===== 2026-12-15T08:41:40 update (nte) | nadare 0.1.0b40 =====\n"
        "+   0.0s [step] Neverness to Everness: syncing 1.5.12 directly\n"
        "+   0.6s [progress] download: 1 MiB / 47 GiB\n"
        "+  90.9s [progress] download: 4.2 GiB / 47 GiB\n"
    )
    app_text = (
        "2026-12-15 08:30:00 INFO    nadare.gui: too old line\n"
        "2026-12-15 08:41:39 INFO    nadare.core.lastdiff: "
        "object patch a.ucas skipped: wrong version\n"
        "2026-12-15 08:41:39 INFO    nadare.core.lastdiff: "
        "object patch b.ucas skipped: wrong version\n"
        "2026-12-15 09:00:00 INFO    nadare.gui: too new line\n"
    )
    entries = logfmt.parse_run_lines(
        run_text,
        app_log_text=app_text,
        include_app_log=True,
        run_end=datetime(2026, 12, 15, 8, 43, 15),
    )
    clocks = [e.clock for e in entries]
    assert "08:41:40" in clocks
    assert "08:43:10" in clocks or "08:43:11" in clocks
    texts = [e.text for e in entries]
    assert any("a.ucas skipped" in t for t in texts)
    assert any(e.kind == "nadare" for e in entries)
    assert not any("too old" in t or "too new" in t for t in texts)


def test_filter_and_collapse_preserve_errors_and_fold_repeats() -> None:
    run_text = (
        "===== 2026-12-15T08:41:40 launch (nte) | nadare 0.1.0b40 =====\n"
        "+   0.1s [step] Starting game\n"
        "+   1.0s [log] info:  DXVK: v2.7\n"
        "+   1.1s [log] info:  Found device: AMD RX 7900\n"
        "+   1.2s [log] warn:  DXVK: Hiding HDR\n"
        "+   2.0s [progress] download: 1 MiB / 10 MiB\n"
        "+   3.0s [progress] download: 5 MiB / 10 MiB\n"
        "+   4.0s error: Crash line 1\n"
        "+   4.1s error: Crash line 2\n"
        "+   4.2s error: Crash line 3\n"
        "+   4.3s [end] failed: Crash line 3 after 4s\n"
    )
    entries = logfmt.parse_run_lines(run_text)

    # Default filter hides Wine/DXVK info noise but keeps warn/error/step.
    hidden = logfmt.filter_entries(entries, level_filter="all", hide_wine_noise=True)
    assert not any("DXVK: v2.7" in e.text for e in hidden)
    assert any("Hiding HDR" in e.text for e in hidden)

    # Errors only keeps errors and failed end.
    errs = logfmt.filter_entries(entries, level_filter="errors", hide_wine_noise=True)
    assert all(e.kind in {"error", "end"} for e in errs)
    assert len([e for e in errs if e.kind == "error"]) == 3

    # Collapsing folds progress and Wine noise (when shown) but NEVER folds errors.
    shown_all = logfmt.filter_entries(entries, level_filter="all", hide_wine_noise=False)
    items = logfmt.collapse_entries(shown_all)
    groups = [it for it in items if isinstance(it, logfmt.CollapsedGroup)]
    assert len(groups) >= 2  # wine info group + progress group
    error_entries = [it for it in items if isinstance(it, logfmt.LogEntry) and it.kind == "error"]
    assert len(error_entries) == 3

    # HTML escapes dangerous chars and includes error anchors and group links.
    html = logfmt.render_run_html(items, expanded_groups=frozenset())
    assert 'href="group:' in html
    assert 'name="err-0"' in html
    assert 'name="err-1"' in html


def test_html_escapes_log_content() -> None:
    entries = [
        logfmt.LogEntry(
            clock="08:41:40",
            timestamp=None,
            kind="error",
            text="<script>alert(1)</script>",
            raw="error: <script>alert(1)</script>",
        )
    ]
    html = logfmt.render_run_html(entries)
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


# ---- GUI: LogsDialog facelift ----------------------------------------------------------------


def test_logs_dialog_facelift_widgets_filters_and_collapse(qapp, tmp_path: Path) -> None:
    now = datetime.now()
    recent = (now - timedelta(seconds=10)).timestamp()
    older = (now - timedelta(minutes=10)).timestamp()
    logs = tmp_path / "logs"
    g = runlog.game_id("nte")

    # Live run holds flock (#2504) so LogsDialog classifies it as Running.
    live = runlog.RunLog("nte", "update", logs_dir=logs)
    live.open()
    live.write_line("[step] Syncing 1.5.12 directly")
    live.write_line("[progress] download: 1 MiB / 47 GiB")
    live.write_line("[progress] download: 2.8 GiB / 47 GiB")
    live.write_line("[progress] download: 4.2 GiB / 47 GiB")
    _make_log(
        logs,
        f"{g}/update-20261215-084044.log",
        """
        ===== 2026-12-15T08:40:44 update (nte) | nadare 0.1.0b40 =====
        +   0.0s [step] Checking files
        +   0.5s [log] info:  DXVK: v2.7
        +   0.7s error: Not enough disk space
        +   0.7s [end] failed: Not enough disk space after 1s
        """,
        older,
    )
    _make_log(
        logs,
        "nadare.log",
        (
            f"{now.strftime('%Y-%m-%d %H:%M:%S')} INFO    nadare.core.lastdiff: "
            "object patch a.ucas skipped: wrong version\n"
            f"{now.strftime('%Y-%m-%d %H:%M:%S')} INFO    nadare.core.lastdiff: "
            "object patch b.ucas skipped: wrong version\n"
        ),
        recent,
    )

    dlg = LogsDialog(["nte"], profile="nte", directory=logs, follow=False)
    try:
        # "Latest run only" is gone (#2516 / #2508).
        assert not hasattr(dlg, "latest_only")
        # Live refresh interval is 2 s (#2516).
        assert dlg._timer.interval() == 2000
        # No horizontal scrollbar and wrapping enabled on the timeline tree (#2508).
        assert dlg.tree.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert dlg.tree.wordWrap() is True
        # Buttons match the revamped labels.
        assert "copy" in dlg.copy.text().lower()
        assert "zip" in dlg.zip_btn.text().lower()
        assert dlg.report_btn.text() == "Report a problem"
        assert dlg.folder.text() == "Open folder"
        # First row is the running update; status strip mentions Running and updating live.
        assert "Running" in dlg.status_strip.text()
        assert "updating live" in dlg.status_strip.text()
        # Detailed mode shows collapsed progress ticks and Wine/DXVK noise; Summary hides them.
        assert "DXVK: v2.7" not in dlg.current_text()
        dlg.mode_detailed_btn.click()
        assert "DXVK: v2.7" in dlg.current_text()
        # Failed update error is visible and Jump to error jumps to it.
        assert "Not enough disk space" in dlg.current_text()
        assert dlg.jump_error_btn.isEnabled()
        dlg.jump_error_btn.click()
    finally:
        dlg.close()
        live.close()
