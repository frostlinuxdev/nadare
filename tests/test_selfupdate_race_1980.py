# SPDX-License-Identifier: GPL-3.0-or-later
"""#1980: a self-update task must not emit on a signals object the flow took with it."""

from __future__ import annotations

import gc
import hashlib
import os
import threading
import time
import weakref
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6 import sip
    from PyQt6.QtCore import QObject, QThreadPool
    from PyQt6.QtWidgets import QApplication
except Exception:  # pragma: no cover - optional GUI dependencies
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import selfupdate
from nadare.core.events import Cancel, Event
from nadare.core.updatecheck import UpdateInfo
from nadare.gui import selfupdate_flow as mod
from nadare.gui.selfupdate_flow import SelfUpdateFlow

NEW_SHA = hashlib.sha256(b"new-bytes").hexdigest()

INFO = UpdateInfo(
    version="0.1.0b20",
    url="https://github.com/frostlinuxdev/nadare/releases/tag/v0.1.0b20",
    name="Nadare 0.1.0b20",
)

NAME = "Nadare-0.1.0b20-x86_64.AppImage"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _steps(tmp_path: Path, **overrides):
    """A stand-in for core.selfupdate: a target in tmp_path and recording fakes."""
    target = tmp_path / "Nadare-0.1.0b19-x86_64.AppImage"
    target.write_bytes(b"old")
    calls: list[str] = []

    def download_verified(url, dest, sha256, *, emit=None, cancel=None, **kw):
        calls.append("download")
        dest.write_bytes(b"new-bytes")
        if emit is not None:
            data = {"stage": "download", "done": 5, "total": 10}
            emit(Event("progress", "x", progress=0.5, data=data))

    def verify_signature(urls, path, **kw):
        calls.append("verify")

    def install_update(new, target_, filename, **kw):
        calls.append("install")
        return selfupdate.install_update(new, target_, filename, **kw)

    steps = SimpleNamespace(
        asset_urls=selfupdate.asset_urls,
        appimage_target=lambda: target,
        expected_sha256=lambda info: SimpleNamespace(sha256=NEW_SHA, source="index"),
        download_verified=download_verified,
        verify_signature=verify_signature,
        install_update=install_update,
        SelfUpdateError=selfupdate.SelfUpdateError,
    )
    for key, value in overrides.items():
        setattr(steps, key, value)
    steps.calls = calls
    steps.target = target
    return steps


def _collect(flow):
    seen: dict[str, list] = {"installed": [], "failed": [], "cancelled": [], "progress": []}
    flow.installed.connect(seen["installed"].append)
    flow.failed.connect(seen["failed"].append)
    flow.cancelled.connect(lambda: seen["cancelled"].append(True))
    flow.progress.connect(lambda done, total: seen["progress"].append((done, total)))
    return seen


def _drain(qapp, rounds: int = 50) -> None:
    for _ in range(rounds):
        qapp.processEvents()
        time.sleep(0.005)


def test_the_signals_survive_the_flow_that_started_the_update(tmp_path, qapp):
    """The flow must not take the signals object down with it while a task may still emit."""
    flow = SelfUpdateFlow(steps=_steps(tmp_path))
    signals = flow._signals
    sip.delete(flow)
    assert not sip.isdeleted(signals), "the flow's signals died with the flow"
    signals.finished.emit()  # no receiver is left, and nothing may read freed memory


def test_closing_the_owner_window_does_not_take_the_signals(tmp_path, qapp):
    """The app's path: Qt deletes the flow with its window, not through sip."""
    owner = QObject()
    flow = SelfUpdateFlow(owner, steps=_steps(tmp_path))
    signals = flow._signals
    sip.delete(owner)  # the window closes; Qt destroys its children
    assert sip.isdeleted(flow)
    assert not sip.isdeleted(signals), "the flow's signals died with its window"
    signals.finished.emit()  # no receiver is left, and nothing may read freed memory


def test_an_emit_whose_signal_was_looked_up_before_the_flow_died_is_safe(tmp_path, qapp):
    """``_emit`` looks the signal up, then emits: the flow can die in between (the crash)."""
    flow = SelfUpdateFlow(steps=_steps(tmp_path))
    signal = flow._signals.finished  # the lookup ``_emit`` does
    sip.delete(flow)  # the window closed on the GUI thread before the emit
    signal.emit()  # the emit half: on freed memory before the fix, this crashed the run


def test_the_task_emits_quietly_once_the_flow_is_gone(qapp):
    """With the flow and its Python wrapper gone, the signals go too: nothing is left to call."""
    flow = SelfUpdateFlow()
    seen: list[str] = []
    flow.failed.connect(seen.append)
    task = mod._Task(INFO, None, Cancel(), flow._signals)
    reference = weakref.ref(flow._signals)
    sip.delete(flow)
    del flow
    gc.collect()
    # A pool task must not own the QObject: Qt deletes its runnable on a pool thread (#1863).
    assert reference() is None, "the task kept the flow's signals alive after it died"
    task._emit("failed", "boom")  # must not raise in the pool thread, and reach no slot
    assert seen == []


def test_deleting_the_flow_while_the_download_blocks_runs_no_slot_and_no_install(tmp_path, qapp):
    """#1980: the flow goes away mid-download; the worker ends quietly and the GUI never waits."""
    started = threading.Event()
    release = threading.Event()

    def blocked(url, dest, sha256, *, emit=None, cancel=None, **kw):
        dest.write_bytes(b"half")
        started.set()
        release.wait(10)  # the GUI thread deletes the flow while this waits
        dest.write_bytes(b"new-bytes")

    steps = _steps(tmp_path, download_verified=blocked)
    flow = SelfUpdateFlow(steps=steps)
    seen = _collect(flow)
    assert flow.start(INFO)
    assert started.wait(5), "the download never started"

    began = time.monotonic()
    sip.delete(flow)  # the window closes while the update downloads
    assert time.monotonic() - began < 2.0, "teardown waited on the running download"

    release.set()
    assert QThreadPool.globalInstance().waitForDone(10_000), "the task never finished"
    _drain(qapp)

    assert seen == {"installed": [], "failed": [], "cancelled": [], "progress": []}
    assert "install" not in steps.calls, "a closed window must not install the update"
    assert steps.target.read_bytes() == b"old"
    assert not (tmp_path / NAME).exists()
    assert not list(tmp_path.glob(".*.download*")), "the worker left its temp file behind"


def teardown_module(module):
    QThreadPool.globalInstance().waitForDone(2000)
