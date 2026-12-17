# SPDX-License-Identifier: GPL-3.0-or-later
"""#2504: shared RunLog writer, UTC header, flock liveness, live cap, CLI run logs, lock UI."""

from __future__ import annotations

import contextlib
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nadare.core import events, movelog, runlog
from nadare.core.config import Config
from nadare.gui.logs_dialog import LogsDialog


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def test_runlog_header_utc_fields_and_permissions(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 7, 41, 40, tzinfo=UTC)
    with runlog.RunLog("nte", "update", logs_dir=tmp_path, now=now) as rl:
        rl.write_line("[step] Syncing files")
        rl.finish(outcome="ok", exit_code=0)
        path = rl.path

    assert path is not None and path.is_file()
    assert (path.stat().st_mode & 0o777) == 0o600
    lines = path.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(
        r"===== 2026-12-15T07:41:40 update \(nte\) \| nadare \S+ =====", lines[0]
    ), lines[0]
    assert re.fullmatch(r"run_id: [0-9a-f]{6}", lines[1]), lines[1]
    assert lines[2] == "started: 2026-12-15T07:41:40Z"
    assert lines[3] == f"pid: {os.getpid()}"
    assert lines[4] in {"build: Flatpak", "build: AppImage", "build: source"}
    end_lines = [ln for ln in lines if "[end]" in ln]
    assert len(end_lines) == 1
    assert "outcome=ok" in end_lines[0] and "exit=0" in end_lines[0] and "duration=" in end_lines[0]


def test_runlog_flock_liveness_running_finished_and_interrupted(tmp_path: Path) -> None:
    # Live run holds flock -> running.
    rl_live = runlog.RunLog("nte", "update", logs_dir=tmp_path)
    rl_live.open()
    try:
        assert rl_live.path is not None
        assert runlog.is_run_locked(rl_live.path) is True
        assert runlog.run_state(rl_live.path) == "running"
    finally:
        # Close WITHOUT finish() -> simulates crash / SIGKILL / os._exit -> interrupted.
        live_path = rl_live.path
        rl_live.close()

    assert live_path is not None
    assert runlog.is_run_locked(live_path) is False
    assert runlog.run_state(live_path) == "interrupted"

    # Finished run with failure -> failed.
    with runlog.RunLog("nte", "launch", logs_dir=tmp_path) as rl_fail:
        rl_fail.finish(outcome="failed", exit_code=139, signal_name="SIGSEGV")
        fail_path = rl_fail.path
    assert fail_path is not None
    assert runlog.is_run_locked(fail_path) is False
    assert runlog.run_state(fail_path) == "failed"


def test_runlog_live_cap_keeps_steps_errors_and_end(tmp_path: Path) -> None:
    with runlog.RunLog("nte", "launch", logs_dir=tmp_path, max_bytes=1024) as rl:
        for i in range(40):
            rl.write_line(f"[log] spam line {i} " + ("x" * 60))
        rl.write_line("[step] Important late step")
        rl.write_line("error: Important late error")
        rl.finish(outcome="failed", reason="crashed")
        path = rl.path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "[warn/runlog]" in text
    assert "spam line 39" not in text
    assert "Important late step" in text
    assert "Important late error" in text
    assert "[end] outcome=failed" in text


def test_prune_game_skips_flock_locked_live_run(tmp_path: Path) -> None:
    rl = runlog.RunLog(
        "nte",
        "install",
        logs_dir=tmp_path,
        now=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    rl.open()
    try:
        assert rl.path is not None
        folder = rl.path.parent
        # Add 7 newer runs so the live run is the oldest and would normally be pruned.
        for i in range(1, 8):
            p = folder / f"install-2026120{i}-120000.log"
            p.write_text("older\n" * 50, encoding="utf-8")
        # Call prune_game WITHOUT protect=[rl.path]; flock alone must save it.
        runlog.prune_game(folder, keep=5, max_bytes=100)
        assert rl.path.exists()
    finally:
        rl.close()


def test_background_runlog_lines_have_offsets(tmp_path: Path) -> None:
    with runlog.RunLog("nte", "status", logs_dir=tmp_path, rolling=True) as rl:
        rl.write_line("[status] checking")
        rl.finish(outcome="ok", exit_code=0)
        path = rl.path

    assert path is not None and path.name == runlog.BACKGROUND_FILE
    lines = path.read_text(encoding="utf-8").splitlines()
    assert any(re.match(r"^\+\s*\d+\.\ds \[status\] checking$", ln) for ln in lines), lines
    assert any(re.match(r"^\+\s*\d+\.\ds \[end\] outcome=ok", ln) for ln in lines), lines


def test_movelog_uses_shared_runlog_header_and_end(tmp_path: Path) -> None:
    path = movelog.write(
        "nte",
        title="NTE",
        src=tmp_path / "src",
        dst=tmp_path / "dst",
        how="renamed",
        outcome="moved",
        logs=tmp_path / "logs",
        now=datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC),
    )
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "run_id: " in text
    assert "started: 2026-12-15T10:00:00Z" in text
    assert "pid: " in text
    assert "build: " in text
    assert "[end] outcome=ok" in text


@pytest.mark.parametrize("cmd", ["install", "update", "launch"])
def test_cli_backend_operations_write_valid_run_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cmd: str
) -> None:
    from nadare import app as app_mod

    logs = tmp_path / "logs"
    cfg_path = tmp_path / "config.json"
    cfg = Config.load(cfg_path)
    cfg.add_profile("nte", backend="direct-nte", title="NTE")
    cfg.save()

    class _StubBackend:
        def __init__(self, emit):
            self._emit = emit

        def requires_notice_ack(self):
            return False

        def install(self):
            self._emit(events.Event("step", "CLI install step"))

        def update(self):
            self._emit(events.Event("step", "CLI update step"))

        def launch(self):
            self._emit(events.Event("step", "CLI launch step"))
            return 0

    monkeypatch.setattr(app_mod.paths, "logs_dir", lambda: logs)
    monkeypatch.setattr(app_mod, "create_backend", lambda _n, _c, emit, cancel: _StubBackend(emit))
    monkeypatch.setattr(app_mod.launchnotice, "refused_launch", lambda *a, **k: None)
    monkeypatch.setattr(
        app_mod,
        "_operation_lock",
        lambda *a, **k: contextlib.nullcontext(),
    )

    rc = app_mod.run_cli(["--config", str(cfg_path), cmd, "-p", "nte"])
    assert rc == 0
    written = list((logs / "nte").glob(f"{cmd}-*.log"))
    assert len(written) == 1
    text = written[0].read_text(encoding="utf-8")
    assert text.startswith("===== ")
    assert "run_id: " in text
    assert "started: " in text
    assert f"CLI {cmd} step" in text
    assert "[end] outcome=ok" in text


def test_logs_dialog_uses_flock_instead_of_mtime_guess(qapp, tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    # 1) Unlocked, just modified 1 second ago, no [end] -> MUST be Interrupted (not Running).
    dead = logs / "nte" / "update-20261215-100000.log"
    dead.parent.mkdir(parents=True)
    dead.write_text(
        "===== 2026-12-15T10:00:00 update (nte) | nadare 0.1.0b41 =====\n"
        "+   0.0s [step] Died right away\n",
        encoding="utf-8",
    )

    # 2) Locked live RunLog with old mtime (10 min ago) -> MUST be Running (not Interrupted).
    rl = runlog.RunLog("nte", "install", logs_dir=logs)
    rl.open()
    try:
        rl.write_line("[step] Still downloading")
        assert rl.path is not None
        old_ts = (datetime.now() - timedelta(minutes=10)).timestamp()
        os.utime(rl.path, (old_ts, old_ts))

        dlg = LogsDialog(["nte"], profile="nte", directory=logs, follow=False)
        try:
            by_path = {str(r.path): r.status for r in dlg._timeline.runs}
            assert by_path[str(dead)] == "interrupted"
            assert by_path[str(rl.path)] == "running"
        finally:
            dlg.close()
    finally:
        rl.close()
