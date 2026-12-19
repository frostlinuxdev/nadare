# SPDX-License-Identifier: GPL-3.0-or-later
"""#2571: the Logs window on All games must not freeze Nadare.

Every follow tick re-read every log file and built a tree item for every line of every run,
collapsed or not, on the GUI thread. With tens of thousands of background runs and a few long
install logs one refresh took longer than the 2 s tick, so the window never got to respond.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nadare.core import runlog, timeline
from nadare.gui import logs_dialog
from nadare.gui.logs_dialog import LogsDialog


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _run(logs: Path, game: str, op: str, when: datetime, rid: str, lines: list[str], outcome="ok"):
    with runlog.RunLog(game, op, logs_dir=logs, now=when, run_id=rid) as rl:
        for line in lines:
            rl.write_line(line)
        rl.finish(outcome=outcome, exit_code=0 if outcome == "ok" else 1)


def _small_logs(tmp_path: Path) -> Path:
    logs = tmp_path / "logs"
    now = datetime.now(UTC)
    _run(logs, "nte", "launch", now - timedelta(minutes=5), "aaaaaa", ["[step] Newest step"])
    _run(logs, "nte", "update", now - timedelta(hours=1), "bbbbbb", ["[step] Older step"])
    _run(
        logs, "pgr", "update", now - timedelta(hours=2), "cccccc",
        ["[step] Checking files", "error: First failure here"], outcome="failed",
    )
    _run(
        logs, "pgr", "launch", now - timedelta(days=1), "dddddd",
        ["[step] Starting", "error: Second failure here"], outcome="failed",
    )
    return logs


def _run_items(dlg: LogsDialog) -> list:
    return [
        dlg.tree.topLevelItem(i)
        for i in range(dlg.tree.topLevelItemCount())
        if dlg.tree.topLevelItem(i).data(0, logs_dialog._ROLE_KIND) == "run"
    ]


def test_collapsed_runs_are_not_built_until_expanded(qapp, tmp_path):
    logs = _small_logs(tmp_path)
    dlg = LogsDialog(["nte", "pgr"], profile=None, directory=logs, follow=False)
    try:
        runs = _run_items(dlg)
        older = next(r for r in runs if "update" in r.text(0).lower() and "nte" in r.text(0))
        assert not older.isExpanded()
        assert older.childCount() == 0  # nothing built for a collapsed run
        older.setExpanded(True)
        texts = [older.child(i).text(0) for i in range(older.childCount())]
        assert any("Older step" in t for t in texts)
    finally:
        dlg.close()


def test_copy_still_holds_the_lines_of_collapsed_runs(qapp, tmp_path):
    logs = _small_logs(tmp_path)
    dlg = LogsDialog(["nte", "pgr"], profile=None, directory=logs, follow=False)
    try:
        text = dlg.current_text()
        assert "Older step" in text
        assert "Second failure here" in text
    finally:
        dlg.close()


def test_jump_to_error_reaches_errors_in_runs_never_built(qapp, tmp_path):
    logs = _small_logs(tmp_path)
    dlg = LogsDialog(["nte", "pgr"], profile=None, directory=logs, follow=False)
    try:
        assert dlg.jump_error_btn.isEnabled()
        seen = []
        # Each failed run holds two error lines: the error and its failed [end] line.
        for _ in range(4):
            dlg.jump_error_btn.click()
            cur = dlg.tree.currentItem()
            assert cur is not None
            seen.append(cur.text(0))
            assert cur.parent() is not None and cur.parent().isExpanded()
        assert any("First failure here" in t for t in seen)
        assert any("Second failure here" in t for t in seen)
    finally:
        dlg.close()


def test_a_tick_reparses_only_the_file_that_changed(qapp, tmp_path, monkeypatch):
    logs = _small_logs(tmp_path)
    dlg = LogsDialog(["nte", "pgr"], profile=None, directory=logs, follow=False)
    try:
        parsed: list[Path] = []
        real = timeline.parse_run_file

        def counting(path, *a, **k):
            parsed.append(Path(path))
            return real(path, *a, **k)

        monkeypatch.setattr(timeline, "parse_run_file", counting)
        _run(logs, "nte", "status", datetime.now(UTC), "eeeeee", ["[step] New status run"])
        dlg._tick()
        assert len(parsed) == 1, parsed
        assert "New status run" in dlg.current_text()
    finally:
        dlg.close()


def test_a_running_run_is_read_again_each_tick(qapp, tmp_path, monkeypatch):
    logs = _small_logs(tmp_path)
    live = runlog.RunLog("nte", "update", logs_dir=logs, now=datetime.now(UTC), run_id="ffffff")
    live.open()
    live.write_line("[step] Live step")
    try:
        cache: dict = {}
        first = timeline.build_timeline(["nte", "pgr"], logs, profile=None, cache=cache)
        assert any(r.status == "running" for r in first.runs)
        live.finish(outcome="ok", exit_code=0)
        live.close()
        second = timeline.build_timeline(["nte", "pgr"], logs, profile=None, cache=cache)
        assert not any(r.status == "running" for r in second.runs)
    finally:
        live.close()


def test_follow_waits_a_full_interval_after_each_refresh(qapp, tmp_path):
    logs = _small_logs(tmp_path)
    dlg = LogsDialog(["nte", "pgr"], profile=None, directory=logs, follow=True)
    try:
        # A repeating timer fires again at once when a refresh overran the interval.
        assert dlg._timer.isSingleShot()
        dlg._tick()
        assert dlg._timer.isActive()
    finally:
        dlg.close()


def _bulk_logs(tmp_path: Path) -> Path:
    """Shaped like a long-used install: many background runs, a few long install logs."""
    logs = tmp_path / "logs"
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for g in range(16):
        game = f"game{g:02d}"
        (logs / game).mkdir(parents=True, exist_ok=True)
        chunks = []
        for i in range(2500):
            ts = (start + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%S")
            chunks.append(
                f"===== {ts} status ({game}) | nadare 0.1.0b42 =====\n"
                f"run_id: {g:02d}{i:04d}\nstarted: {ts}Z\n"
                "+   0.0s [end] outcome=ok exit=0 duration=0s after 0s\n"
            )
        (logs / game / "background.log").write_text("".join(chunks), encoding="utf-8")
    for n in range(3):
        _run(
            logs, "game00", "install", start - timedelta(days=n + 1), f"in{n:04d}",
            [f"[step] unpacked /home/someone/Games/file-{i}.pak" for i in range(9000)],
        )
    return logs


def test_all_games_with_a_long_history_does_little_work_per_tick(qapp, tmp_path, monkeypatch):
    """Counts work, not seconds: a wall-clock budget is flaky on a shared CI runner.

    Before #2571 each tick parsed all 16 background logs and built every line of all three
    long installs (27,000 leaves), about 11 s on a real history of this shape.
    """
    logs = _bulk_logs(tmp_path)
    games = sorted(p.name for p in logs.iterdir() if p.is_dir())
    dlg = LogsDialog(games, profile=None, directory=logs, follow=False)
    try:
        parsed: list[Path] = []
        real_parse = timeline.parse_run_file
        monkeypatch.setattr(
            timeline,
            "parse_run_file",
            lambda path, *a, **k: (parsed.append(Path(path)), real_parse(path, *a, **k))[1],
        )
        leaves: list[int] = []
        real_leaf = LogsDialog._add_event_leaf
        monkeypatch.setattr(
            LogsDialog,
            "_add_event_leaf",
            lambda self, *a, **k: (leaves.append(1), real_leaf(self, *a, **k))[1],
        )
        with (logs / "game03" / "background.log").open("a", encoding="utf-8") as fh:
            fh.write(
                "===== 2026-12-19T13:51:04 status (game03) | nadare 0.1.0b42 =====\n"
                "run_id: zzzzzz\nstarted: 2026-12-19T13:51:04Z\n"
                "+   0.0s [end] outcome=ok exit=0 duration=0s after 0s\n"
            )
        dlg._tick()
        assert parsed == [logs / "game03" / "background.log"]
        # Only the newest install starts expanded; the two collapsed ones are not built.
        assert len(leaves) <= 9_100, len(leaves)
    finally:
        dlg.close()
