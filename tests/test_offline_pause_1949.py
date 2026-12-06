# SPDX-License-Identifier: GPL-3.0-or-later
"""Connection monitor: pause downloads on connection loss and auto-resume (#1949)."""

from __future__ import annotations

import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtCore import QThreadPool
    from PyQt6.QtWidgets import QApplication
except Exception:  # pragma: no cover - optional GUI dependencies
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import artwork, transfer
from nadare.core.config import Config
from nadare.core.connection_monitor import (
    CHECK_INTERVAL_S,
    FAILURE_THRESHOLD,
    ConnectionMonitor,
)
from nadare.core.events import Event
from nadare.gui.downloads_page import DownloadRow, DownloadsPage, row_badge
from nadare.gui.main_window import MainWindow
from nadare.gui.workers import BackendController


class FakeClock:
    """Deterministic monotonic clock for connection monitor tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeProbe:
    """Scripted reachability probe recording every (host, port) checked."""

    def __init__(self, responses: list[bool] | None = None, *, default: bool = True) -> None:
        self._responses = list(responses or [])
        self._default = default
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host: str, port: int) -> bool:
        self.calls.append((host, port))
        if self._responses:
            return self._responses.pop(0)
        return self._default


class FakeWorker:
    """Controllable worker stand-in for BackendController tests."""

    def __init__(self, controller: BackendController, profile: str, operation: str, payload=None):
        self._controller = controller
        self._profile = profile
        self.operation = operation
        self.payload = payload
        self.running = True
        self.cancel_calls = 0
        self.defer_cancel = False

    def isRunning(self) -> bool:  # noqa: N802 - Qt naming
        return self.running

    def cancel(self) -> None:
        self.cancel_calls += 1
        if self.running and not self.defer_cancel:
            self.running = False
            self._controller._on_cancelled(self._profile, self.operation, self)

    def finish_ok(self) -> None:
        if self.running:
            self.running = False
            self._controller._on_succeeded(self._profile, self.operation, 0, self)

    def fail(self, message: str = "drop") -> None:
        if self.running:
            self.running = False
            self._controller._on_failed(self._profile, self.operation, message, self)

    def setParent(self, _parent) -> None:  # noqa: N802 - Qt naming
        pass

    def wait(self, _ms: int = 0) -> bool:
        return True


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_real_art(monkeypatch):
    monkeypatch.setattr(artwork, "fetch", lambda *args, **kwargs: None)


def _make_controller(
    tmp_path: Path,
    monkeypatch,
    *,
    probe: FakeProbe,
    clock: FakeClock,
    max_concurrent: int = 1,
) -> tuple[BackendController, dict[str, FakeWorker]]:
    config = Config.load(tmp_path / "config.json")
    config.data["max_concurrent_installs"] = max_concurrent
    for name in ("a", "b", "c"):
        config.add_profile(name, backend="direct-pgr", title=name.upper())
    config.add_profile("w", backend="wine", title="W")
    config.save()

    workers: dict[str, FakeWorker] = {}

    def fake_spawn(self, profile, operation, payload=None):
        if self._closed:
            return False
        worker = FakeWorker(self, profile, operation, payload)
        self._workers[profile] = worker
        workers[profile] = worker
        self.busy.emit(profile, operation, True)
        self._sync_connection_monitor()
        return True

    monkeypatch.setattr(BackendController, "_spawn", fake_spawn)
    monitor = ConnectionMonitor(probe=probe, clock=clock)
    controller = BackendController(config, connection_monitor=monitor)
    return controller, workers


# ---- pure ConnectionMonitor state machine -----------------------------------


def test_monitor_checks_every_5s_and_pauses_after_3_consecutive_failures():
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, False, True])
    monitor = ConnectionMonitor(probe=probe, clock=clock)

    assert CHECK_INTERVAL_S == 5.0
    assert FAILURE_THRESHOLD == 3

    monitor.start()
    # Before 5 s have elapsed, no probe is run.
    clock.advance(4.9)
    assert monitor.step("cdn.example.com", 443) is None
    assert probe.calls == []

    # Failure 1 at t=5.0
    clock.advance(0.1)
    assert monitor.step("cdn.example.com", 443) == "degraded"
    assert not monitor.is_offline

    # Failure 2 at t=10.0
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "degraded"
    assert not monitor.is_offline

    # Failure 3 at t=15.0 -> pause!
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "pause"
    assert monitor.is_offline

    # Failure 4 while already offline does not re-trigger pause.
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "degraded"
    assert monitor.is_offline

    # Reachability returns at t=25.0 -> resume!
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "resume"
    assert not monitor.is_offline
    assert probe.calls == [("cdn.example.com", 443)] * 5


def test_monitor_resets_failure_count_after_a_successful_probe():
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, True, False, False, False])
    monitor = ConnectionMonitor(probe=probe, clock=clock)
    monitor.start()

    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "degraded"
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "degraded"
    # Success resets the streak.
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "ok"
    assert monitor.consecutive_failures == 0
    assert not monitor.is_offline

    # Now 3 fresh failures are required to trigger pause.
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "degraded"
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "degraded"
    clock.advance(5.0)
    assert monitor.step("cdn.example.com", 443) == "pause"
    assert monitor.is_offline


def test_monitor_fallback_skips_probing_when_no_host_is_known():
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False])
    monitor = ConnectionMonitor(probe=probe, clock=clock)
    monitor.start()

    for _ in range(4):
        clock.advance(5.0)
        assert monitor.step(None, 443) is None
        assert monitor.step("", 443) is None
    assert probe.calls == []
    assert not monitor.is_offline


# ---- transfer endpoint tracking ---------------------------------------------


def test_transfer_measurement_records_last_endpoint_host_and_port():
    events: list[Event] = []
    with transfer.measure(2, events.append) as measurement:
        measurement.opened_response("https://cdn.example.com/pkg/game.bin?token=secret", True)
        assert measurement.last_endpoint == ("cdn.example.com", 443)
        measurement.opened_response("http://mirror.example.net:8080/chunk.bin", True)
        assert measurement.last_endpoint == ("mirror.example.net", 8080)


def test_download_emit_progress_includes_active_endpoint_and_controller_observes_it(
    tmp_path, qapp, monkeypatch
):
    from nadare.core import download

    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False])
    controller, workers = _make_controller(tmp_path, monkeypatch, probe=probe, clock=clock)
    try:
        assert controller.start("a", "install")
        captured: list[Event] = []
        with transfer.measure(1, None) as measurement:
            measurement.opened_response("https://dl.example.org/file.bin", True)
            download._emit_progress(captured.append, "download", 1024, 4096)
        assert captured
        ev = captured[0]
        assert ev.data["host"] == "dl.example.org"
        assert ev.data["port"] == 443

        controller._observe_event("a", "install", ev)
        for _ in range(3):
            clock.advance(5.0)
            controller.poll_connection()
        assert controller.is_offline_paused("a")
        assert probe.calls == [("dl.example.org", 443)] * 3
    finally:
        controller.shutdown()


def test_async_monitor_tick_runs_probe_on_pool_and_ignores_stale_after_cancel(
    tmp_path, qapp, monkeypatch
):
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False])
    controller, workers = _make_controller(tmp_path, monkeypatch, probe=probe, clock=clock)
    try:
        assert controller.start("a", "install")
        controller.set_download_host("a", "cdn.example.com", 443)

        for _ in range(3):
            clock.advance(5.0)
            controller._on_monitor_tick()
            assert QThreadPool.globalInstance().waitForDone(2000)
            qapp.processEvents()

        assert controller.is_offline_paused("a")

        # Simulate a stale probe failure from an earlier epoch arriving after restart:
        # without the epoch check it would corrupt the new monitor's failure count.
        old_epoch = controller._monitor_epoch
        controller.cancel("a")
        assert controller.start("b", "install")
        controller.set_download_host("b", "cdn.example.com", 443)
        assert controller._connection_monitor.consecutive_failures == 0
        controller._on_probe_done(old_epoch, False)
        assert controller._connection_monitor.consecutive_failures == 0
    finally:
        controller.shutdown()


# ---- BackendController integration ------------------------------------------


def test_controller_pauses_running_job_after_3_failures_and_resumes_when_online(
    tmp_path, qapp, monkeypatch
):
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, True])
    controller, workers = _make_controller(tmp_path, monkeypatch, probe=probe, clock=clock)
    try:
        assert controller.start("a", "install")
        controller.set_download_host("a", "cdn.example.com", 443)

        # 2 failures: still running
        for _ in range(2):
            clock.advance(5.0)
            controller.poll_connection()
        assert controller.running_operation("a") == "install"
        assert not controller.is_paused("a")

        # 3rd failure: paused offline
        clock.advance(5.0)
        controller.poll_connection()
        assert controller.running_operation("a") == ""
        assert controller.is_paused("a")
        assert controller.is_offline_paused("a")
        assert probe.calls == [("cdn.example.com", 443)] * 3

        # Connection returns: auto-resumes!
        clock.advance(5.0)
        controller.poll_connection()
        assert controller.running_operation("a") == "install"
        assert not controller.is_paused("a")
        assert not controller.is_offline_paused("a")
    finally:
        controller.shutdown()


def test_user_paused_job_stays_paused_when_connection_returns(tmp_path, qapp, monkeypatch):
    """Nearest neighbouring case: user-paused jobs must NEVER be auto-resumed."""
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, True])
    controller, _workers = _make_controller(
        tmp_path, monkeypatch, probe=probe, clock=clock, max_concurrent=2
    )
    try:
        assert controller.start("a", "install")
        assert controller.start("b", "install")
        controller.set_download_host("a", "cdn.example.com", 443)
        controller.set_download_host("b", "cdn.example.com", 443)

        # User pauses "a" explicitly; "b" keeps running.
        assert controller.pause("a")
        assert controller.is_paused("a")
        assert not controller.is_offline_paused("a")

        # Network drops: 3 failures pause "b" (offline), while "a" stays user-paused.
        for _ in range(3):
            clock.advance(5.0)
            controller.poll_connection()
        assert controller.is_paused("a") and not controller.is_offline_paused("a")
        assert controller.is_paused("b") and controller.is_offline_paused("b")

        # Connection returns: only "b" auto-resumes; "a" stays paused!
        clock.advance(5.0)
        controller.poll_connection()
        assert controller.is_paused("a") and not controller.is_offline_paused("a")
        assert controller.running_operation("b") == "install"
        assert not controller.is_paused("b")
    finally:
        controller.shutdown()


def test_waiting_job_does_not_start_while_offline_and_runs_after_resume(
    tmp_path, qapp, monkeypatch
):
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, True])
    controller, workers = _make_controller(
        tmp_path, monkeypatch, probe=probe, clock=clock, max_concurrent=1
    )
    try:
        assert controller.start("a", "install")
        assert controller.start("b", "install")  # waiting behind "a"
        controller.set_download_host("a", "cdn.example.com", 443)

        # 3 failures pause "a" offline; "b" must stay waiting, NOT grab the slot offline.
        for _ in range(3):
            clock.advance(5.0)
            controller.poll_connection()
        assert controller.is_offline_paused("a")
        assert controller.is_waiting("b")
        assert controller.running_operation("b") == ""

        # Connection returns: "a" resumes first, "b" still waits until "a" finishes.
        clock.advance(5.0)
        controller.poll_connection()
        assert controller.running_operation("a") == "install"
        assert controller.is_waiting("b")

        # Once "a" finishes, "b" starts normally.
        workers["a"].finish_ok()
        assert controller.running_operation("b") == "install"
    finally:
        controller.shutdown()


def test_fallback_non_resumable_or_no_host_keeps_old_behaviour(tmp_path, qapp, monkeypatch):
    """Fallback: wine (not resumable) and no-host jobs stay running."""
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, False])
    controller, _workers = _make_controller(
        tmp_path, monkeypatch, probe=probe, clock=clock, max_concurrent=2
    )
    try:
        # Wine cannot resume from disk: monitor must not pause it even if a host is reported.
        assert controller.start("w", "install")
        controller.set_download_host("w", "cdn.example.com", 443)
        # "a" has no download host reported yet: monitor has no endpoint to probe.
        assert controller.start("a", "install")

        for _ in range(4):
            clock.advance(5.0)
            controller.poll_connection()

        assert controller.running_operation("w") == "install"
        assert controller.running_operation("a") == "install"
        assert not controller.is_paused("w")
        assert not controller.is_paused("a")
        assert probe.calls == []
    finally:
        controller.shutdown()


def test_cancel_stops_the_monitor_and_leaves_no_lingering_threads(tmp_path, qapp, monkeypatch):
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, False])
    controller, workers = _make_controller(tmp_path, monkeypatch, probe=probe, clock=clock)
    threads_before = set(threading.enumerate())
    try:
        assert controller.start("a", "install")
        controller.set_download_host("a", "cdn.example.com", 443)
        assert controller._connection_monitor.is_active
        assert controller._monitor_timer.isActive()

        # Cancel stops the monitor immediately, even if the worker thread has not exited yet.
        workers["a"].defer_cancel = True
        controller.cancel("a")
        assert not controller._connection_monitor.is_active
        assert not controller._monitor_timer.isActive()

        # Further ticks do not probe anything.
        clock.advance(10.0)
        assert controller.poll_connection() is None
        assert probe.calls == []
    finally:
        controller.shutdown()
    QThreadPool.globalInstance().waitForDone(2000)
    new_threads = [t for t in threading.enumerate() if t not in threads_before and t.is_alive()]
    assert new_threads == []


def test_cancel_of_offline_paused_job_stops_monitor(tmp_path, qapp, monkeypatch):
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, True])
    controller, workers = _make_controller(tmp_path, monkeypatch, probe=probe, clock=clock)
    try:
        assert controller.start("a", "install")
        controller.set_download_host("a", "cdn.example.com", 443)

        for _ in range(3):
            clock.advance(5.0)
            controller.poll_connection()
        assert controller.is_offline_paused("a")
        assert controller._connection_monitor.is_active

        # Cancelling the offline-paused job stops the monitor and prevents later resume.
        controller.cancel("a")
        assert not controller.is_paused("a")
        assert not controller.is_offline_paused("a")
        assert not controller._connection_monitor.is_active
        assert not controller._monitor_timer.isActive()

        clock.advance(5.0)
        assert controller.poll_connection() is None
        assert controller.running_operation("a") == ""
    finally:
        controller.shutdown()


# ---- DownloadsPage & MainWindow presentation --------------------------------


def test_downloads_page_shows_paused_offline_state(qapp):
    page = DownloadsPage()
    page.resize(900, 600)
    page.show()
    try:
        assert row_badge("paused_offline", "install") == ("warn", "PAUSED: OFFLINE")
        page.set_rows(
            [
                DownloadRow("a", "Game A", "install", "paused_offline"),
                DownloadRow("b", "Game B", "install", "paused"),
            ]
        )
        offline_row = page.row("a")
        user_row = page.row("b")
        assert offline_row is not None and user_row is not None
        assert offline_row.badge.text() == "PAUSED: OFFLINE"
        assert offline_row.badge.property("state") == "warn"
        assert "offline" in offline_row.status_label.text().lower()
        assert offline_row.resume_btn.isVisibleTo(page)
        assert offline_row.cancel_btn.isVisibleTo(page)
        assert not offline_row.bar.isVisibleTo(page)

        assert user_row.badge.text() == "PAUSED"
        assert user_row.badge.property("state") == "muted"
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()


def test_main_window_downloads_page_reflects_offline_pause_and_resume(tmp_path, qapp, monkeypatch):
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, True])

    def fake_spawn(self, profile, operation, payload=None):
        if operation in ("status", "news", "media", "check_update"):
            return True
        worker = FakeWorker(self, profile, operation, payload)
        self._workers[profile] = worker
        self.busy.emit(profile, operation, True)
        self._sync_connection_monitor()
        return True

    monkeypatch.setattr(BackendController, "_spawn", fake_spawn)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("a", backend="direct-pgr", title="Alpha")
    config.add_profile("b", backend="direct-pgr", title="Beta")
    config.save()

    window = MainWindow(config)
    window.controller.set_connection_monitor(ConnectionMonitor(probe=probe, clock=clock))
    try:
        window.controller.start("a", "install")
        window.controller.set_download_host("a", "cdn.example.com", 443)
        window.show_downloads()

        for _ in range(3):
            clock.advance(5.0)
            window.controller.poll_connection()

        row = window.downloads.row("a")
        assert row is not None
        assert row.badge.text() == "PAUSED: OFFLINE"
        assert "offline" in row.status_label.text().lower()

        # Connection returns -> row goes back to running!
        clock.advance(5.0)
        window.controller.poll_connection()
        row = window.downloads.row("a")
        assert row is not None
        assert row.badge.text() == "INSTALLING"
    finally:
        window.controller._workers.clear()
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_probe_goes_to_the_https_proxy_when_one_applies(monkeypatch):
    """Behind a proxy the origin is not reachable directly; probing it would pause forever."""
    from nadare.core import connection_monitor as cm

    seen = []

    class _Sock:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_connect(address, timeout=None):
        seen.append(address)
        return _Sock()

    monkeypatch.setattr(cm.socket, "create_connection", fake_connect)
    monkeypatch.setenv("https_proxy", "http://proxy.lan:3128")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    assert cm.probe_host("cdn.example.com", 443) is True
    assert seen == [("proxy.lan", 3128)]

    seen.clear()
    monkeypatch.setenv("no_proxy", "example.com")
    assert cm.probe_host("cdn.example.com", 443) is True
    assert seen == [("cdn.example.com", 443)]


@pytest.mark.parametrize("ending", ["cancel", "forget", "fail", "succeed"])
def test_waiting_queue_releases_after_offline_end_2268(tmp_path, qapp, monkeypatch, ending):
    """Ending the last offline download must release queued downloads (#2268)."""
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, True])
    controller, workers = _make_controller(tmp_path, monkeypatch, probe=probe, clock=clock)
    try:
        assert controller.start("a", "install")
        controller.set_download_host("a", "cdn.example.com", 443)
        assert controller.start("b", "install")
        assert controller.is_waiting("b")

        if ending in ("fail", "succeed"):
            workers["a"].defer_cancel = True

        for _ in range(3):
            clock.advance(5.0)
            controller.poll_connection()

        assert controller.is_waiting("b")
        if ending == "cancel":
            assert controller.is_offline_paused("a")
            controller.cancel("a")
        elif ending == "forget":
            assert controller.is_offline_paused("a")
            controller.forget("a")
        elif ending == "fail":
            workers["a"].fail("drop")
        else:
            workers["a"].finish_ok()

        assert controller.running_operation("b") == "install"
        assert not controller.is_waiting("b")
    finally:
        controller._workers.clear()
        controller.shutdown(wait_ms=100)


def test_waiting_queue_stays_held_while_another_download_remains_offline_2268(
    tmp_path, qapp, monkeypatch
):
    """Cancelling one offline-paused job keeps the queue held while another is offline (#2268)."""
    clock = FakeClock(0.0)
    probe = FakeProbe([False, False, False, True])
    controller, _workers = _make_controller(
        tmp_path, monkeypatch, probe=probe, clock=clock, max_concurrent=2
    )
    try:
        assert controller.start("a", "install")
        assert controller.start("c", "install")
        controller.set_download_host("a", "cdn.example.com", 443)
        controller.set_download_host("c", "cdn.example.com", 443)
        assert controller.start("b", "install")
        assert controller.is_waiting("b")

        for _ in range(3):
            clock.advance(5.0)
            controller.poll_connection()

        assert controller.is_offline_paused("a")
        assert controller.is_offline_paused("c")

        controller.cancel("a")
        assert controller.is_waiting("b")
        assert controller.running_operation("b") == ""
    finally:
        controller._workers.clear()
        controller.shutdown(wait_ms=100)
