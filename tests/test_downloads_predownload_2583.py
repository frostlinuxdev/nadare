# SPDX-License-Identifier: GPL-3.0-or-later
"""Predownloads share the Downloads page but keep their own controller (#2583)."""

import pytest
from test_downloads_window import _close, _window, no_real_art  # noqa: F401

from nadare.core.backends import Status
from nadare.core.events import Event


@pytest.fixture
def window(tmp_path, monkeypatch, qapp):
    win = _window(tmp_path, monkeypatch)
    win._on_result("a", "status", Status("installed", data={
        "predownload_version": "4.0.0", "update_available": True, "latest_version": "3.9",
    }))
    win.show_downloads()
    yield win
    win.predownloads._workers.clear()
    _close(win, qapp)


def test_offer_beside_update_and_live_progress(window):
    page = window.downloads
    assert page.row("a") is not None
    row = page.row("predownload:a")
    assert row.title_label.text() == "A 4.0.0 (predownload)"
    assert "available early" in row.status_label.text()
    assert page.update_all_btn.isHidden()
    row.update_btn.click()
    assert window.predownloads.is_busy("a")
    window.predownloads.backend_event.emit("a", Event("progress", "Packages", 0.42))
    assert row.bar.value() == 42
    assert row.status_label.text() == "Packages"
    assert not row.pause_btn.isHidden()
    assert window._download_rows()[-1].state == "running"


def test_pause_resume_cancel_own_worker(window):
    runner = window.predownloads
    runner.start("a", "predownload")
    row = window.downloads.row("predownload:a")
    row.pause_btn.click()
    runner._on_cancelled("a", "predownload", runner._workers["a"])
    assert runner.is_paused("a")
    assert not row.resume_btn.isHidden()
    row.resume_btn.click()
    assert runner.is_busy("a")
    row.pause_btn.click()
    runner._on_cancelled("a", "predownload", runner._workers["a"])
    row.cancel_btn.click()
    assert not runner.is_paused("a")
    assert not window.controller.is_busy("a")


def test_finished_row_follows_receipt(window):
    runner = window.predownloads
    runner.start("a", "predownload")
    runner._on_succeeded("a", "predownload", 0, runner._workers["a"])
    window._on_result("a", "status", Status("installed", data={
        "predownload_version": "4.0.0", "predownload_ready": True,
    }))
    row = window.downloads.row("predownload:a")
    assert "4.0.0 ready" in row.status_label.text()
    assert row.cancel_btn.isHidden() and row.update_btn.isHidden()


def test_failed_row_can_retry(window, monkeypatch):
    monkeypatch.setattr(window, "_show_predownload_error", lambda *_: None)
    runner = window.predownloads
    runner.start("a", "predownload")
    runner._on_failed("a", "predownload", "Disk full", runner._workers["a"])
    row = window.downloads.row("predownload:a")
    assert "Disk full" in row.status_label.text()
    assert window.downloads_button.text() == "Downloads (2)"
    row.update_btn.click()
    assert runner.is_busy("a")


def test_transfer_speed_and_eta_survive_navigation(window, monkeypatch):
    import time

    window.show_library()
    window.predownloads.start("a", "predownload")
    with monkeypatch.context() as clock:
        for tick in range(9):
            clock.setattr(time, "monotonic", lambda t=tick: 100 + t * 2)
            window.predownloads.backend_event.emit(
                "a", Event("progress", "Files", (34 + tick) / 100, {"total": 4096 * 1024**2})
            )
    window.show_downloads()
    row = window.downloads.row("predownload:a")
    assert row.bar.value() == 42
    assert "MiB/s" in row.eta_label.text()
    assert "left" in row.eta_label.text()


def test_paused_predownload_keeps_play_and_resumes_from_line(window):
    runner = window.predownloads
    runner.start("a", "predownload")
    window.downloads.row("predownload:a").pause_btn.click()
    runner._on_cancelled("a", "predownload", runner._workers["a"])
    window.open_game("a")
    page = window.game
    page.set_status(Status("installed", data={"predownload_version": "4.0.0"}))
    assert page.primary.text() == "LAUNCH"
    assert page.cancel_paused_button.isHidden() and page.console.isHidden()
    assert "paused" in page.predownload_btn.text() and "Resume" in page.predownload_btn.text()
    page.action_requested.disconnect()
    seen = []
    page.action_requested.connect(seen.append)
    page.primary.click()
    assert seen == ["launch"]
    page.predownload_btn.click()
    assert runner.is_busy("a") and not runner.is_paused("a")
    runner.pause("a")
    runner._on_cancelled("a", "predownload", runner._workers["a"])
    assert "Resume" in page.predownload_btn.text()
    runner.cancel("a")
    assert "Download now" in page.predownload_btn.text()
