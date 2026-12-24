# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2503: reachable Logs/Report in Settings & failures, and Copied button feedback."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - optional GUI dependencies
    from PyQt6.QtCore import QThreadPool
    from PyQt6.QtWidgets import QApplication, QMessageBox
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.config import Config
from nadare.core.report import build_report
from nadare.gui.logs_dialog import LogsDialog
from nadare.gui.main_window import MainWindow
from nadare.gui.support_report import ReportDialog
from nadare.gui.system_check import SystemCheckDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _window(tmp_path: Path, *, games: tuple[str, ...] = ()) -> MainWindow:
    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.data["notify_when_done"] = False
    for name in games:
        config.add_profile(name, backend="wine", title=name.upper())
    return MainWindow(config)


def _close(window: MainWindow, qapp: QApplication) -> None:
    window.controller._workers.clear()
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_app_only_settings_keeps_logs_and_report_visible_and_opens_app_scope(
    tmp_path: Path, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """App-only Settings keeps Open logs & Report visible and opens app scope (#2503)."""
    from nadare.gui import logs_dialog, support_report

    window = _window(tmp_path, games=("alpha",))
    logs_calls: list[dict[str, object]] = []
    report_calls: list[dict[str, object]] = []

    class _StubLogs:
        def __init__(self, profiles, *, profile=None, parent=None, game_folders=None):
            logs_calls.append({"profiles": list(profiles), "profile": profile})
            self.report_requested = type("_Sig", (), {"connect": lambda self, fn: None})()

        def setAttribute(self, *_a) -> None:  # noqa: N802 - Qt naming
            pass

        def show(self) -> None:
            pass

    class _StubReportDialog:
        def __init__(self, parent, profile: str):
            report_calls.append({"dialog_profile": profile})

        def setAttribute(self, _attribute) -> None:
            pass

        def show(self) -> None:
            pass

        def set_report(self, _text: str) -> None:
            pass

    class _StubReportTask:
        def __init__(self, config_data, profile: str, config_path=None):
            report_calls.append({"task_profile": profile})
            finished = type("_F", (), {"connect": lambda self, fn: None})()
            self.signals = type("_Sig", (), {"finished": finished})()

    monkeypatch.setattr(logs_dialog, "LogsDialog", _StubLogs)
    monkeypatch.setattr(support_report, "ReportDialog", _StubReportDialog)
    monkeypatch.setattr(support_report, "ReportTask", _StubReportTask)
    monkeypatch.setattr(QThreadPool, "start", lambda _pool, _task: None)

    try:
        window.show_library()
        window.open_settings()
        page = window.settings

        assert page.remove_button.isHidden()
        assert not page.logs_button.isHidden()
        assert not page.report_button.isHidden()

        page.logs_button.click()
        assert logs_calls == [{"profiles": ["alpha"], "profile": None}]

        page.report_button.click()
        assert report_calls == [{"dialog_profile": ""}, {"task_profile": ""}]
    finally:
        _close(window, qapp)


def test_app_level_report_does_not_fall_back_to_active_game(tmp_path: Path) -> None:
    """Explicit empty profile_name builds an app-level report, not active_profile's (#2503)."""
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "nadare.log").write_text("app-level line\n", encoding="utf-8")
    (logs / "alpha").mkdir()
    (logs / "alpha" / "launch-20261215-100000.log").write_text(
        "alpha-only line\n", encoding="utf-8"
    )

    text = build_report(
        {
            "active_profile": "alpha",
            "profiles": {"alpha": {"backend": "wine", "title": "Alpha Secret Title"}},
        },
        profile_name="",
        logs_path=logs,
        profiles_path=tmp_path / "profiles",
        run_command=lambda *a, **k: "unavailable",
        proc_root=tmp_path / "proc",
    )

    assert "app-level line" in text
    assert "Alpha Secret Title" not in text
    assert "alpha-only line" not in text


def _capture_message_box(monkeypatch: pytest.MonkeyPatch, click_label: str):
    """Stub QMessageBox.exec to inspect buttons and simulate clicking ``click_label``."""
    seen: list[dict[str, object]] = []

    def fake_exec(box: QMessageBox) -> int:
        labels = [btn.text() for btn in box.buttons()]
        seen.append({"title": box.windowTitle(), "text": box.text(), "buttons": labels})
        for btn in box.buttons():
            if btn.text() == click_label:
                box._clicked_override = btn  # type: ignore[attr-defined]
                break
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(
        QMessageBox,
        "clickedButton",
        lambda self: getattr(self, "_clicked_override", None),
    )
    return seen


def test_other_game_failure_dialog_offers_open_logs_for_that_game(
    tmp_path: Path, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off-page operation failure offers Open logs and opens that game's logs (#2503)."""
    window = _window(tmp_path, games=("alpha", "beta"))
    opened: list[str] = []
    monkeypatch.setattr(window, "_show_logs", opened.append)

    try:
        window.open_game("alpha")

        seen = _capture_message_box(monkeypatch, "Open logs")
        window._on_failed("beta", "update", "disk full")
        assert len(seen) == 1
        assert "BETA" in str(seen[0]["title"])
        assert "Open logs" in seen[0]["buttons"]
        assert opened == ["beta"]

        opened.clear()
        seen_close = _capture_message_box(monkeypatch, "Close")
        window._on_failed("beta", "update", "disk full")
        assert len(seen_close) == 1
        assert opened == []
    finally:
        _close(window, qapp)


def test_predownload_failure_dialog_offers_open_logs_for_that_game(
    tmp_path: Path, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Predownload failure dialog offers Open logs and opens that game's logs (#2503)."""
    window = _window(tmp_path, games=("alpha", "beta"))
    opened: list[str] = []
    monkeypatch.setattr(window, "_show_logs", opened.append)

    try:
        seen = _capture_message_box(monkeypatch, "Open logs")
        window._on_predownload_failed("beta", "predownload", "checksum mismatch")
        assert len(seen) == 1
        assert "Open logs" in seen[0]["buttons"]
        assert "BETA" in str(seen[0]["text"])
        assert opened == ["beta"]

        opened.clear()
        seen_close = _capture_message_box(monkeypatch, "Close")
        window._on_predownload_failed("beta", "predownload", "checksum mismatch")
        assert len(seen_close) == 1
        assert opened == []
    finally:
        _close(window, qapp)


def _assert_copied_feedback(button, expected_original: str) -> None:
    assert button.text() == expected_original
    button.click()
    assert button.text() == "Copied"
    timer = getattr(button, "_copied_timer", None)
    assert timer is not None
    assert timer.isSingleShot()
    assert timer.interval() == 2000
    assert timer.isActive()

    # Clicking again before 2 s must keep "Copied" and still restore the original label.
    button.click()
    assert button.text() == "Copied"
    timer.timeout.emit()
    assert button.text() == expected_original


def test_copy_buttons_show_copied_for_2s_then_restore(tmp_path: Path, qapp: QApplication) -> None:
    """Logs, Report a problem, and System check Copy buttons show Copied for 2 s (#2503)."""
    (tmp_path / "nadare.log").write_text("hello log\n", encoding="utf-8")

    logs_dlg = LogsDialog(["g"], profile=None, directory=tmp_path, follow=False)
    report_dlg = ReportDialog(None, "g")
    report_dlg.set_report("report body")
    check_dlg = SystemCheckDialog(None, {"profiles": {}})
    check_dlg._show_result("GPU: ok")
    try:
        _assert_copied_feedback(logs_dlg.copy, "Copy")
        assert QApplication.clipboard().text() == logs_dlg.current_text()

        _assert_copied_feedback(report_dlg.copy_button, "Copy to clipboard")
        assert QApplication.clipboard().text() == "report body"

        _assert_copied_feedback(check_dlg.copy_button, "Copy to clipboard")
        assert QApplication.clipboard().text() == "GPU: ok"
    finally:
        for dlg in (logs_dlg, report_dlg, check_dlg):
            dlg.close()
            dlg.deleteLater()
        qapp.processEvents()
