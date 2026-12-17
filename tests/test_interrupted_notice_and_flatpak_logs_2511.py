# SPDX-License-Identifier: GPL-3.0-or-later
"""#2511: one-time startup notice after an interrupted run; copy logs on move-to-flatpak."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from nadare.core import flatpakmove, paths, runlog
from nadare.core.config import Config
from nadare.gui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def test_unseen_interrupted_runs_detects_once_and_skips_live_or_finished(tmp_path: Path) -> None:
    logs = tmp_path / "logs"

    # Game A: interrupted run (closed without finish).
    rl_a = runlog.RunLog("nte", "update", logs_dir=logs)
    rl_a.open()
    rl_a.write_line("[step] downloading")
    path_a = rl_a.path
    rl_a.close()

    # Game B: finished run (has [end]).
    with runlog.RunLog("wuwa", "launch", logs_dir=logs) as rl_b:
        rl_b.finish(outcome="ok", exit_code=0)

    # Game C: still running (flock held).
    rl_c = runlog.RunLog("zzz", "install", logs_dir=logs)
    rl_c.open()
    try:
        found = runlog.unseen_interrupted_runs(["nte", "wuwa", "zzz"], logs_dir=logs)
        assert len(found) == 1
        assert found[0].profile == "nte"
        assert found[0].operation == "update"
        assert found[0].path == path_a

        # Marking seen suppresses repeat notices.
        runlog.mark_interrupted_seen(found, logs_dir=logs)
        assert runlog.unseen_interrupted_runs(["nte", "wuwa", "zzz"], logs_dir=logs) == []

        # A newer interrupted run later IS detected again.
        rl_a2 = runlog.RunLog(
            "nte",
            "launch",
            logs_dir=logs,
            now=datetime(2099, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
        rl_a2.open()
        rl_a2.close()
        found2 = runlog.unseen_interrupted_runs(["nte", "wuwa", "zzz"], logs_dir=logs)
        assert len(found2) == 1 and found2[0].operation == "launch"
    finally:
        rl_c.close()


def test_main_window_interrupted_notice_shown_once_with_actions(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / "logs"
    monkeypatch.setattr(paths, "logs_dir", lambda: logs)

    rl = runlog.RunLog("nte", "update", logs_dir=logs)
    rl.open()
    rl.write_line("[step] interrupted")
    rl.close()

    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("nte", backend="direct-nte", title="Neverness to Everness")
    win = MainWindow(cfg)

    opened_logs: list[str] = []
    opened_reports: list[str] = []
    monkeypatch.setattr(win, "_show_logs", lambda p: opened_logs.append(p))
    monkeypatch.setattr(win, "_show_support_report", lambda p: opened_reports.append(p))

    box_calls: list[list[str]] = []

    def fake_exec(self_box: QMessageBox) -> int:
        labels = [b.text() for b in self_box.buttons()]
        box_calls.append(labels)
        # Click "Open logs" button on first call.
        for b in self_box.buttons():
            if b.text() == "Open logs":
                self_box._nadare_clicked = b  # type: ignore[attr-defined]
                monkeypatch.setattr(self_box, "clickedButton", lambda btn=b: btn)
                break
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    try:
        shown = win.check_interrupted_runs()
        assert len(shown) == 1
        assert len(box_calls) == 1
        assert "Open logs" in box_calls[0]
        assert "Report a problem" in box_calls[0]
        assert opened_logs == ["nte"]

        # Second call does not show the notice again.
        assert win.check_interrupted_runs() == []
        assert len(box_calls) == 1
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_flatpakmove_copies_logs_dir_to_flatpak_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    data = home / ".local" / "share" / "nadare"
    conf = home / ".config" / "nadare"
    state = home / ".local" / "state" / "nadare"
    logs = state / "logs"
    (data / "profiles" / "nte").mkdir(parents=True)
    conf.mkdir(parents=True)
    (logs / "nte").mkdir(parents=True)
    (logs / "nadare.log").write_text("app line\n", encoding="utf-8")
    (logs / "nadare.log.lock").write_text("", encoding="utf-8")
    (logs / "nte" / "update-20261215-084140.log").write_text("run line\n", encoding="utf-8")

    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setattr(flatpakmove.sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(flatpakmove, "_running_games", lambda *a, **k: [])

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["flatpak", "info"]:
            return SimpleNamespace(returncode=0, stdout="ok")
        if cmd[:2] == ["flatpak", "ps"]:
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=1, stdout="")

    cfg = Config.load(conf / "config.json")
    cfg.add_profile("nte", backend="direct-nte", title="NTE")
    cfg.save()

    flatpakmove.move(cfg, home=home, run=fake_run)

    dst_logs = flatpakmove.logs_target(home)
    assert (dst_logs / "nadare.log").read_text(encoding="utf-8") == "app line\n"
    copied_run = dst_logs / "nte" / "update-20261215-084140.log"
    assert copied_run.read_text(encoding="utf-8") == "run line\n"
    assert (copied_run.stat().st_mode & 0o777) == 0o600
    assert not (dst_logs / "nadare.log.lock").exists()
