# SPDX-License-Identifier: GPL-3.0-or-later
"""#2093 option 1: the notices feed is read again while Nadare stays open."""

from __future__ import annotations

import pytest

from nadare.core import notices, paths

URL = "https://idx.example/notices.json"
HOUR = 3600


class _Fetch:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def __call__(self, url, timeout):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _doc(nid="n1"):
    return {"notices": [{"id": nid, "text": "Installs fail.", "severity": "warn"}]}


@pytest.fixture
def cache_home(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")
    return tmp_path / "cache"


# ---- core ---------------------------------------------------------------------------------
def test_a_shorter_fresh_window_reads_a_half_hour_old_copy_again(cache_home):
    fetch = _Fetch(_doc())
    notices.load(URL, fetch=fetch, now=1000.0)
    notices.load(
        URL, fetch=fetch, now=1000.0 + 10 * 60, fresh_seconds=notices.AFTER_FAILURE_SECONDS
    )
    assert fetch.calls == 1  # ten minutes old: still fresh enough
    fetch.answer = _doc("n2")
    got = notices.load(
        URL, fetch=fetch, now=1000.0 + 31 * 60, fresh_seconds=notices.AFTER_FAILURE_SECONDS
    )
    assert fetch.calls == 2
    assert [x.id for x in got] == ["n2"]


def test_the_default_window_is_fifteen_minutes(cache_home):
    fetch = _Fetch(_doc())
    notices.load(URL, fetch=fetch, now=1000.0)
    notices.load(URL, fetch=fetch, now=1000.0 + 900)
    assert fetch.calls == 2


def test_the_failure_backoff_still_holds_with_a_shorter_window(cache_home):
    fetch = _Fetch(OSError("down"))
    notices.load(URL, fetch=fetch, now=1000.0)
    notices.load(
        URL, fetch=fetch, now=1000.0 + 40 * 60, fresh_seconds=notices.AFTER_FAILURE_SECONDS
    )
    assert fetch.calls == 1  # one hour backoff after a failed fetch


def test_the_refresh_constants():
    assert notices.AFTER_FAILURE_SECONDS == 15 * 60
    assert notices.FRESH_SECONDS == 15 * 60


# ---- main window --------------------------------------------------------------------------
pytest.importorskip("PyQt6.QtWidgets")


def _window(tmp_path, monkeypatch, calls, **config_values):
    from nadare.core import updatecheck
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    monkeypatch.setattr(updatecheck, "check_latest", lambda: None)

    def load(*a, **k):
        calls.append(k.get("fresh_seconds"))
        return []

    monkeypatch.setattr(notices, "load", load)
    from nadare.gui.main_window_parts import operations

    monkeypatch.setattr(operations.QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(operations.QMessageBox, "exec", lambda self: 0)
    config = Config.load(tmp_path / "config.json")
    config.data.update(config_values)
    return MainWindow(config)


def _wait(qapp, predicate, seconds=3.0):
    import time

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _close(window, qapp):
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_a_timer_reads_the_feed_again_after_sleep(tmp_path, qapp, monkeypatch):
    calls = []
    window = _window(tmp_path, monkeypatch, calls)
    try:
        assert _wait(qapp, lambda: len(calls) == 1)
        timer = window._notices_timer
        assert timer.isActive() and not timer.isSingleShot()
        assert calls == [0]
        assert 30_000 <= timer.interval() <= 45_000
        timer.timeout.emit()
        assert calls == [0]
        window._notice_checked_at -= 901
        timer.timeout.emit()
        assert _wait(qapp, lambda: len(calls) == 2)
    finally:
        _close(window, qapp)


def test_a_failed_operation_reads_the_feed_again_if_half_an_hour_old(tmp_path, qapp, monkeypatch):
    calls = []
    window = _window(tmp_path, monkeypatch, calls)
    try:
        assert _wait(qapp, lambda: len(calls) == 1)
        window._on_failed("nope", "install", "boom")
        assert _wait(qapp, lambda: len(calls) == 2)
        assert calls[-1] == notices.AFTER_FAILURE_SECONDS
    finally:
        _close(window, qapp)


def test_with_notices_off_nothing_is_read_again(tmp_path, qapp, monkeypatch):
    calls = []
    window = _window(tmp_path, monkeypatch, calls, check_notices=False)
    try:
        window._notices_timer.timeout.emit()
        window._on_failed("nope", "install", "boom")
        assert not _wait(qapp, lambda: bool(calls), seconds=0.5)
        assert not window._notices_timer.isActive()
    finally:
        _close(window, qapp)
