# SPDX-License-Identifier: GPL-3.0-or-later

import threading
from types import SimpleNamespace

import pytest
from test_downloads_window import _close, _window, no_real_art  # noqa: F401

from nadare.core import process
from nadare.core.backends import Status
from nadare.gui import main_window
from nadare.gui.workers import BackendWorker


@pytest.fixture
def window(tmp_path, monkeypatch, qapp):
    win = _window(tmp_path, monkeypatch)
    monkeypatch.setattr(win, "_confirm_action", lambda *args: True)
    yield win
    _close(win, qapp)


def _status(**extra):
    data = dict(update_available=True, latest_version="2.1", update_download_bytes=52428800)
    data.update(extra)
    return Status("installed", "2.0", data=data)


def test_updates_follow_status_without_starting_work(window, monkeypatch):
    calls = []
    monkeypatch.setattr(window, "_start", lambda *a, **kw: calls.append(a))
    window._on_result("a", "status", _status())
    window._on_result("b", "status", _status(update_available=False))
    assert "1" in window.downloads_button.text()
    assert "available" in window.downloads_button.toolTip()
    window.show_downloads()
    assert window.downloads.row_profiles() == ["a"]
    row = window.downloads.row("a")
    assert row.title_label.text() == "A"
    assert all(part in row.status_label.text() for part in ("2.0", "2.1", "50", "MiB"))
    assert row.update_btn.isVisibleTo(row)
    assert not row.cancel_btn.isVisibleTo(row)
    assert not calls
    window._on_result("a", "status", _status(update_available=False))
    assert window.downloads.row_profiles() == []
    assert window.downloads_button.text() == "Downloads"


def test_update_uses_game_action_and_keeps_each_row(window, monkeypatch, qapp):
    for name in "abc":
        window._snapshot(name)["status"] = _status()
    page = window.downloads
    window.show_downloads()
    window.show()
    qapp.processEvents()
    rows = [page.row(name) for name in "abc"]
    assert all(rows)
    positions = [row.y() for row in rows]
    calls = []
    original = window._on_game_action

    def action(operation, profile=None):
        calls.append((operation, profile))
        original(operation, profile)

    monkeypatch.setattr(window, "_on_game_action", action)
    rows[1].update_btn.click()
    qapp.processEvents()
    assert calls == [("update", "b")]
    assert window.controller.install_overview().running == [("b", "update")]
    assert not rows[1].update_btn.isVisibleTo(rows[1])
    assert rows[1].bar.isVisibleTo(rows[1])
    for _ in range(3):
        window._refresh_downloads()
    assert page.row_profiles() == list("abc")
    assert rows == [page.row(name) for name in "abc"]
    assert [row.y() for row in rows] == positions


def test_unchanged_downloads_skip_layout_and_apply(window, monkeypatch):
    window._snapshot("a")["status"] = _status()
    window.show_downloads()
    page = window.downloads
    row = page.row("a")
    assert row is not None
    monkeypatch.setattr(row, "apply", lambda *_: pytest.fail("repainted"))
    monkeypatch.setattr(page._list, "takeAt", lambda *_: pytest.fail("rebuilt"))
    window._refresh_downloads()
    window._snapshot("b")["status"] = _status()
    window._refresh_downloads()
    assert page.row_profiles() == ["a", "b"]


def test_update_all_uses_queue_and_skips_running_and_launcher(window):
    for name in "abcw":
        window._snapshot(name)["status"] = _status()
    window._snapshot("b")["status"].running = True
    window._snapshot("w")["status"].data["launcher_open"] = True
    window.show_downloads()
    page = window.downloads
    for name, reason in (("b", "game"), ("w", "launcher")):
        row = page.row(name)
        assert row is not None
        assert reason in row.status_label.text().lower()
        assert not row.update_btn.isVisibleTo(row)
    assert page.update_all_btn.isVisibleTo(page)
    page.update_all_btn.click()
    overview = window.controller.install_overview()
    assert list(overview.running) == [("a", "update")]
    assert list(overview.waiting) == [("c", "update")]
    assert not page.update_all_btn.isVisibleTo(page)
    assert page.row_profiles() == list("abcw")


def test_status_worker_reports_launcher(window):
    worker = BackendWorker(window.config, "a", "status")
    results = []
    worker.result.connect(results.append)
    worker._dispatch(SimpleNamespace(status=_status, launcher_open=lambda: True))
    assert results[0].data.get("launcher_open") is True


def test_download_reads_stay_off_gui_thread(window, monkeypatch, qtbot):
    gui = threading.get_ident()
    reads = []
    window._snapshot("a")["status"] = _status()
    monkeypatch.setattr(
        process,
        "operation_in_progress",
        lambda name: reads.append(("lock", threading.get_ident())) or False,
    )
    monkeypatch.setattr(
        main_window,
        "profile_art_candidates",
        lambda p: reads.append(("art", threading.get_ident())) or [],
    )
    window.show_downloads()
    qtbot.waitUntil(lambda: {k for k, _ in reads} == {"lock", "art"})
    assert all(thread != gui for _, thread in reads)


def _interrupted(update=True, **extra):
    """An install or update that stopped part-way on disk (its marker is in the install)."""
    data = dict(incomplete=True, update_interrupted=update, update_available=update)
    if update:
        data["latest_version"] = "2.1"
    data.update(extra)
    return Status("installed" if update else "not_installed", "2.0" if update else "", data=data)


def test_an_interrupted_update_is_listed_with_resume(window, monkeypatch, qapp):
    # An update that stopped part-way (a crash, a closed window, another day) is still owed:
    # Downloads lists it with Resume, the same action as the game page's RESUME (#2570).
    window._snapshot("a")["status"] = _interrupted()
    window._refresh_downloads()
    assert "1" in window.downloads_button.text()
    window.show_downloads()
    page = window.downloads
    row = page.row("a")
    assert row is not None
    assert row.badge.text() == "UPDATE INTERRUPTED"
    assert row.update_btn.isVisibleTo(row)
    assert row.update_btn.text() == "Resume"
    assert all(part in row.status_label.text() for part in ("2.0", "2.1"))
    assert not row.cancel_btn.isVisibleTo(row)
    calls = []
    monkeypatch.setattr(
        window, "_on_game_action", lambda op, profile=None: calls.append((op, profile))
    )
    row.update_btn.click()
    qapp.processEvents()
    assert calls == [("install", "a")]


def test_an_interrupted_install_is_listed_with_resume(window, monkeypatch):
    window._snapshot("a")["status"] = _interrupted(update=False)
    window.show_downloads()
    row = window.downloads.row("a")
    assert row is not None
    assert row.badge.text() == "INSTALL INTERRUPTED"
    assert row.update_btn.text() == "Resume"
    calls = []
    monkeypatch.setattr(
        window, "_on_game_action", lambda op, profile=None: calls.append((op, profile))
    )
    row.update_btn.click()
    assert calls == [("install", "a")]


def test_an_interrupted_row_waits_while_the_game_runs(window):
    window._snapshot("a")["status"] = _interrupted()
    window._snapshot("a")["status"].running = True
    window.show_downloads()
    row = window.downloads.row("a")
    assert row is not None
    assert "game" in row.status_label.text().lower()
    assert not row.update_btn.isVisibleTo(row)


def test_update_all_resumes_interrupted_updates_not_installs(window):
    window._snapshot("a")["status"] = _status()
    window._snapshot("b")["status"] = _interrupted()
    window._snapshot("c")["status"] = _interrupted(update=False)
    window.show_downloads()
    page = window.downloads
    assert page.update_all_btn.isVisibleTo(page)
    page.update_all_btn.click()
    overview = window.controller.install_overview()
    queued = list(overview.running) + list(overview.waiting)
    assert ("a", "update") in queued
    assert ("b", "install") in queued
    assert all(name != "c" for name, _ in queued)


def test_a_resumed_row_says_update_again_once_finished(window):
    # One widget per game: the Resume label must not stick once the row is a plain update.
    window._snapshot("a")["status"] = _interrupted()
    window.show_downloads()
    row = window.downloads.row("a")
    window._on_result("a", "status", _status())
    window.show_downloads()
    assert window.downloads.row("a") is row
    assert row.update_btn.text() == "Update"
    assert row.badge.text() == "UPDATE AVAILABLE"
