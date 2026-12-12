# SPDX-License-Identifier: GPL-3.0-or-later
"""#2281 items 5 and 6: loose-file progress on resume and stalls, and the largest files first.

A resumed ``.part`` already holds bytes: the bar shows them before any worker starts, and they
are not counted as fetched again. While no bytes arrive the same figure is said again every
little while, so the speed the window measures falls to zero instead of freezing. The work
queue starts with the largest files, so the slow tail is small files.
"""

from __future__ import annotations

import threading
import time

from nadare.core import directdl as dd
from nadare.core.eta import SpeedMeter
from nadare.core.events import Event


def _progress(rf, done):
    return Event(
        "progress",
        f"download: {done}/{rf.size}",
        progress=done / rf.size,
        data={"stage": "download", "done": done, "total": rf.size},
    )


def _plan(monkeypatch, sizes):
    files = tuple(
        dd.RemoteFile(f"f{i}.bin", f"https://example.invalid/{i}", s) for i, s in enumerate(sizes)
    )
    monkeypatch.setattr(dd, "plan_missing", lambda *a, **k: (list(files), []))
    return dd.Plan("T", "1", files=files), files


def _resume_run(tmp_path, monkeypatch, part_name, *, existing=False):
    plan, (rf,) = _plan(monkeypatch, [1000])
    if existing:
        (tmp_path / "f0.bin").write_bytes(b"o" * 10)
    (tmp_path / part_name).write_bytes(b"x" * 600)
    seen: list[Event] = []
    before_download: list[Event] = []

    def fake(rf, dest, *, emit=None, cancel=None, pool=None, redirect_allowed=None):
        before_download.extend(seen)
        emit(_progress(rf, 600))  # the downloader starts its count at the resume offset
        emit(_progress(rf, 1000))

    monkeypatch.setattr(dd, "_download_remote", fake)
    summary = dd.sync(plan, tmp_path, emit=seen.append, workers=1)
    return seen, before_download, summary


def test_a_resumed_part_shows_its_bytes_before_the_workers_start(tmp_path, monkeypatch):
    _seen, before, _summary = _resume_run(tmp_path, monkeypatch, "f0.bin.part")
    progress = [e for e in before if e.kind == "progress"]
    assert progress, "no progress before the download started"
    assert progress[-1].data["done"] == 600
    assert progress[-1].data["total"] == 1000


def test_resumed_bytes_are_not_counted_as_fetched(tmp_path, monkeypatch):
    seen, _before, summary = _resume_run(tmp_path, monkeypatch, "f0.bin.part")
    assert summary.fetched_bytes == 400
    dones = [e.data["done"] for e in seen if e.kind == "progress"]
    assert dones == sorted(dones) and dones[-1] == 1000


def test_a_resumed_replacement_counts_its_staged_part(tmp_path, monkeypatch):
    """An installed file being replaced resumes ``<name>.nadare-new.part``, not ``<name>.part``."""
    _seen, before, summary = _resume_run(
        tmp_path, monkeypatch, "f0.bin.nadare-new.part", existing=True
    )
    progress = [e for e in before if e.kind == "progress"]
    assert progress and progress[-1].data["done"] == 600
    assert summary.fetched_bytes == 400


def test_no_part_means_no_early_event(tmp_path, monkeypatch):
    _seen, before, summary = _resume_run(tmp_path, monkeypatch, "unrelated.part")
    assert not [e for e in before if e.kind == "progress"]
    assert summary.fetched_bytes == 1000


def test_a_stall_repeats_the_figure_so_the_speed_falls_to_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(dd._OverallProgress, "STALL_REPEAT", 0.05)
    plan, _files = _plan(monkeypatch, [1000])
    stamped: list[tuple[float, Event]] = []
    lock = threading.Lock()

    def record(event):
        with lock:
            stamped.append((time.monotonic(), event))

    def fake(rf, dest, *, emit=None, cancel=None, pool=None, redirect_allowed=None):
        emit(_progress(rf, 100))
        emit(_progress(rf, 400))
        time.sleep(0.6)  # the server goes quiet
        emit(_progress(rf, 1000))

    monkeypatch.setattr(dd, "_download_remote", fake)
    dd.sync(plan, tmp_path, emit=record, workers=1)
    stalled = [(t, e) for t, e in stamped if e.kind == "progress" and e.data["done"] == 400]
    assert len(stalled) >= 4, "the figure was not said again during the stall"
    meter = SpeedMeter(0.2)
    rates = [meter.update(e.data["done"], t) for t, e in stamped if e.kind == "progress"]
    assert 0.0 in rates  # the stall reads as no speed, not the last one
    # Nothing is said after the sync returned.
    count = len(stamped)
    time.sleep(0.2)
    assert len(stamped) == count


def test_the_largest_files_start_first(tmp_path, monkeypatch):
    plan, _files = _plan(monkeypatch, [10, 5000, 300, 5000, 70])
    order: list[str] = []

    def fake(rf, dest, *, emit=None, cancel=None, pool=None, redirect_allowed=None):
        order.append(rf.path)

    monkeypatch.setattr(dd, "_download_remote", fake)
    dd.sync(plan, tmp_path, workers=1)
    # Equal sizes keep their manifest order.
    assert order == ["f1.bin", "f3.bin", "f2.bin", "f4.bin", "f0.bin"]
