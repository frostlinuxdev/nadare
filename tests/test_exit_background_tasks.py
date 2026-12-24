# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Closing the window while the thread pool still works (#1062).

PyQt deletes the objects Python owns when the interpreter ends. A pool task that finished after
that emitted on a deleted object and the program ended with a segmentation fault.
"""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest
from PyQt6.QtCore import QObject, QThreadPool

from nadare import gui
from nadare.core import imagecodec
from nadare.core import logging as nadare_logging
from nadare.core.config import Config
from nadare.gui import images, pooltasks, workers


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


@pytest.fixture
def release(qapp):
    """Set by a test (and always at its end) to let its blocked tasks go."""
    event = threading.Event()
    yield event
    event.set()
    QThreadPool.globalInstance().waitForDone(5000)


def _start(func, **kwargs):
    task = workers.CallTask(func, **kwargs)
    QThreadPool.globalInstance().start(task)
    return task.signals  # the pool owns the task


def test_the_pool_is_waited_for(release):
    finished = []
    signals = _start(lambda: (time.sleep(0.3), finished.append(True)))
    assert pooltasks.wait_for_exit(5000)
    assert finished == [True]
    assert signals is not None


def test_work_that_changes_files_is_never_cut_off(release):
    finished = []
    signals = _start(lambda: (time.sleep(0.5), finished.append(True)))
    assert pooltasks.wait_for_exit(50)  # far longer than the grace period
    assert finished == [True]
    assert signals is not None


def test_a_picture_download_may_be_left_behind(release):
    running = threading.Event()
    signals = _start(lambda: (running.set(), release.wait(20)), droppable=True)
    assert running.wait(5)
    before = time.monotonic()
    assert not pooltasks.wait_for_exit(100)
    assert time.monotonic() - before < 5
    assert signals is not None


def test_downloads_do_not_hold_up_work_that_must_finish(release):
    """A move still in the queue gets its turn although downloads take every thread."""
    pool = QThreadPool.globalInstance()
    limit = pool.maxThreadCount()
    pool.setMaxThreadCount(1)
    try:
        running = threading.Event()
        kept = [_start(lambda: (running.set(), release.wait(20)), droppable=True)]
        assert running.wait(5)
        moved, fetched = [], []
        kept.append(_start(lambda: fetched.append(True), droppable=True))
        kept.append(_start(lambda: (time.sleep(0.3), moved.append(True))))
        assert not pooltasks.wait_for_exit(50)
        assert moved == [True]
        assert fetched == []  # nobody is left to look at it
        assert pool.maxThreadCount() == 1
    finally:
        pool.setMaxThreadCount(limit)


def test_a_queued_picture_is_not_decoded_for_a_closed_window(release):
    pool = QThreadPool.globalInstance()
    limit = pool.maxThreadCount()
    pool.setMaxThreadCount(1)
    try:
        signals = _start(lambda: time.sleep(0.3))
        decoded = []
        shared = images._TaskSignals()
        pool.start(images._DecodeTask(
            ("k",), shared, "x", 1, 1, True, lambda *_a, **_k: decoded.append(True)
        ))
        assert pooltasks.wait_for_exit(5000)
        assert decoded == []
        assert signals is not None
    finally:
        pool.setMaxThreadCount(limit)


def _run_window(tmp_path, monkeypatch) -> int:
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(nadare_logging, "install_stack_dump", lambda: None)
    monkeypatch.setattr(workers, "wait_detached", lambda _ms: True)
    monkeypatch.setattr(imagecodec, "close", lambda: True)
    monkeypatch.setattr(gui, "_install_signal_handlers", lambda _w: {})
    monkeypatch.setattr(gui, "_application", lambda: type("App", (), {"exec": lambda _s: 7})())
    monkeypatch.setattr(gui, "open_window", lambda *_a, **_k: QObject())
    monkeypatch.setattr(gui, "_startup_notes", lambda _cfg: [])
    cfg = Config.load(tmp_path / "config.json")
    cfg.data["lock_to_single_instance"] = False
    return gui.run(cfg)


def test_closing_the_window_waits_for_the_pool(tmp_path, monkeypatch, release):
    finished = []
    signals = _start(lambda: (time.sleep(0.5), finished.append(True)))
    assert _run_window(tmp_path, monkeypatch) == 7
    assert finished == [True]
    assert signals is not None


def test_a_download_left_behind_ends_the_program_at_once(tmp_path, monkeypatch, release):
    """Python must not clean up under a thread that is still running."""

    class Exited(Exception):
        pass

    def leave(code):
        raise Exited(code)

    monkeypatch.setattr(pooltasks, "wait_for_exit", lambda *_a: False)
    monkeypatch.setattr(os, "_exit", leave)
    with pytest.raises(Exited, match="7"):
        _run_window(tmp_path, monkeypatch)
