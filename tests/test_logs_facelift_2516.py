# SPDX-License-Identifier: GPL-3.0-or-later
"""#2516: the Logs dialog: the header line and the window."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from nadare.core import runlog, timeline
from nadare.gui import logs_dialog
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


# ---- the header line above the timeline --------------------------------------------------------
@pytest.mark.parametrize("field", ["failure_reason", "note"])
def test_the_header_line_escapes_text_from_a_log(field: str) -> None:
    started = datetime(2026, 12, 14, 8, 41, tzinfo=UTC)
    values = {"failure_reason": "", "note": "", field: "<script>alert(1)</script>"}
    run = timeline.TimelineRun(
        profile="demo",
        game_id="demo",
        op="install",
        run_id=None,
        path=None,
        status="failed",
        started=started,
        ended=started,
        duration_secs=3.0,
        build="",
        pid=None,
        error_count=1,
        events=(),
        **values,
    )
    html = logs_dialog._status_strip_html(run)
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
