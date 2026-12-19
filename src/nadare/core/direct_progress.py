# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Aggregate progress for direct downloads (#2322)."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import diskspace, runlog, sophon
from . import download as download_module
from .direct_plan import Archive, RemoteFile, _archive_size, _is_streamed_archive, _transfer_size
from .events import Emitter, Event, emitter


class SyncSummary(dict):
    """What :func:`sync` returns: ``{"downloaded": n, "skipped": m}``, plus ``fetched_bytes``.

    ``fetched_bytes`` (an attribute, so the dict compares as before) is what came over the
    network: loose files and packs fetched now, files taken from the predownload left out (#1830).
    """

    def __init__(self, *, downloaded: int, skipped: int, fetched_bytes: int) -> None:
        super().__init__(downloaded=downloaded, skipped=skipped)
        self.fetched_bytes = fetched_bytes


class _OverallProgress:
    """One overall ``done / total`` for a batch of loose files downloaded in parallel (#780).

    Every worker reports its own file's counter, so the raw events jump between 156 MB, 7 KB and
    5 KB totals. This sums them, never goes backwards, and emits at most every ``INTERVAL`` s.
    """

    INTERVAL = 0.25
    #: Seconds without new bytes before the same figure is said again: a speed measured over a
    #: window then falls to zero during a stall instead of keeping its last value (#2281).
    STALL_REPEAT = 1.0

    def __init__(self, files: Sequence[RemoteFile], emit: Emitter | None) -> None:
        self._say = emitter(emit)
        self._lock = threading.Lock()
        self._file_total = {rf.path: int(_transfer_size(rf) or 0) for rf in files}
        self._file_done = dict.fromkeys(self._file_total, 0)
        self._total = sum(self._file_total.values())
        self._done = 0
        self._cached = 0
        self._resumed = 0
        self._last = float("-inf")

    def count_parts(self, files: Sequence[RemoteFile], root: Path) -> None:
        """Count what each file's ``.part`` already holds, before any worker starts (#2281).

        A resume then shows its real share at once, and those bytes are not fetched again."""
        from .directdl import _part_bytes

        with self._lock:
            for rf in files:
                have = min(_part_bytes(rf, root), self._file_total[rf.path])
                if have > self._file_done[rf.path]:
                    self._done += have - self._file_done[rf.path]
                    self._resumed += have - self._file_done[rf.path]
                    self._file_done[rf.path] = have
            if self._resumed:
                self._last = time.monotonic()
                self._publish()

    @contextlib.contextmanager
    def repeating(self) -> Iterator[None]:
        """While open, say the same figure again after :attr:`STALL_REPEAT` s without bytes."""
        stop = threading.Event()
        measurement = download_module.current_transfer()

        def run() -> None:
            download_module.inherit_transfer(measurement)  # the connection count stays right
            while not stop.wait(self.STALL_REPEAT):
                with self._lock:
                    now = time.monotonic()
                    if now - self._last >= self.STALL_REPEAT:
                        self._last = now
                        self._publish()

        thread = runlog.spawn_thread(run, name="nadare-progress-repeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def sink(self, rf: RemoteFile) -> Emitter:
        """The emitter one file's download reports to: progress is summed, the rest passes on."""

        def forward(event: Event) -> None:
            data = event.data if isinstance(event.data, dict) else {}
            if event.kind == "progress" and data.get("stage") == "download":
                self._update(rf.path, int(data.get("done") or 0), int(data.get("total") or 0))
            else:
                if event.kind == "log":
                    kept = data.get("chunk_repair_kept")
                    if isinstance(kept, int) and not isinstance(kept, bool) and kept > 0:
                        with self._lock:
                            self._cached += kept
                self._say(event)

        return forward

    def finished(self, rf: RemoteFile) -> None:
        """A file that needed no download (or just ended) counts as complete."""
        self._update(rf.path, self._file_total[rf.path], self._file_total[rf.path])

    def from_cache(self, rf: RemoteFile) -> None:
        """A file the predownload already had: complete, but not fetched now (#1830)."""
        with self._lock:
            self._cached += self._file_total[rf.path] - self._file_done[rf.path]
        self.finished(rf)

    @property
    def fetched(self) -> int:
        """Bytes that came over the network in this sync, cache hits left out."""
        with self._lock:
            return max(0, self._done - self._cached - self._resumed)

    def _update(self, path: str, done: int, total: int) -> None:
        with self._lock:
            if total > self._file_total[path]:
                self._total += total - self._file_total[path]
                self._file_total[path] = total
            if done > self._file_done[path]:
                self._done += done - self._file_done[path]
                self._file_done[path] = done
            now = time.monotonic()
            if now - self._last >= self.INTERVAL:
                self._last = now
                self._publish()

    def _publish(self) -> None:
        if self._total > 0:
            download_module._emit_progress(self._say, "download", self._done, self._total)

    def flush(self) -> None:
        """Say where things stand now, whatever the throttle."""
        with self._lock:
            self._publish()


class _PackProgress:
    """One overall ``done / total`` across packs, including overlapping downloads.

    Each pack's download reports its own ``done / total``, so with 20 packs (Reverse: 1999,
    31 GiB) the bar filled and said "less than a minute left" 20 times. Each pack's bytes are
    tracked independently and summed out of all packs' planned bytes, so overlapping pack N and
    pack N+1 both move the bar without jumping ahead, going backwards, or exceeding the total.
    A pack that reports another total (a streamed one fetches ranges, not the whole archive) is
    scaled to its planned share.
    """

    def __init__(self, archives: Sequence[Archive], emit: Emitter | None) -> None:
        self._say = emitter(emit)
        self._lock = threading.Lock()
        self._planned_sizes = [_archive_size(archive) for archive in archives]
        self._sizes = [
            0 if _is_streamed_archive(archive) else size
            for archive, size in zip(archives, self._planned_sizes, strict=True)
        ]
        self._pack_done = [0] * len(self._sizes)
        self._total = sum(self._sizes)
        self._done = 0
        self._progress = 0.0
        self._foreground = 0

    def set_foreground(self, index: int) -> None:
        """Mark ``index`` as the foreground pack whose step events belong in the header."""
        with self._lock:
            self._foreground = index

    def finished(self, index: int) -> None:
        """Count pack ``index`` as fully downloaded (including packs reused from cache)."""
        with self._lock:
            size = self._sizes[index]
        if size > 0:
            self._advance(index, size, {"stage": "download"})

    def _advance(self, index: int, done: int, data: Mapping[str, Any]) -> None:
        with self._lock:
            size = self._sizes[index]
            if size <= 0:
                return
            clamped = max(0, min(done, size))
            if clamped <= self._pack_done[index]:
                return
            self._pack_done[index] = clamped
            overall = min(self._total, sum(self._pack_done))
            if overall <= self._done:
                return
            self._done = overall
            self._progress = max(self._progress, overall / self._total)
            sizes = f"{diskspace.human_size(overall)} / {diskspace.human_size(self._total)}"
            self._say(
                Event(
                    "progress",
                    f"download: {sizes}",
                    progress=self._progress,
                    data={**data, "done": overall, "total": self._total},
                )
            )

    def sink(self, index: int) -> Emitter:
        """The emitter pack ``index`` reports to: its download progress adds into overall."""

        def forward(event: Event) -> None:
            data = event.data if isinstance(event.data, dict) else {}
            if event.kind == "step":
                with self._lock:
                    if index != self._foreground:
                        return
                    self._say(event)
                return
            if event.kind != "progress" or data.get("stage") != "download":
                self._say(event)
                return
            done = int(data.get("done") or 0)
            reported = int(data.get("total") or 0)
            with self._lock:
                size = self._sizes[index]
                if size <= 0:
                    adopted = self._planned_sizes[index] or (reported if reported > 0 else 0)
                    if adopted > 0:
                        self._sizes[index] = adopted
                        self._total += adopted
                        size = adopted
                    elif self._total > 0:
                        return
                    else:
                        if done > self._done:
                            self._done = done
                            self._say(event)
                        return
            if reported > 0 and reported != size:
                done = done * size // reported
            self._advance(index, done, data)

        return forward


class _SophonProgress:
    """Turns each package's own progress into one bar across every package (#2196).

    A package's planned size is the publisher's figure until its own progress names the
    manifest's total, which then replaces it. Done is every earlier package plus this one's.
    """

    def __init__(self, packages: Sequence[sophon.SophonPackage], say: Emitter) -> None:
        self._sizes = [max(0, int(pkg.size or 0)) for pkg in packages]
        self._say = say

    def emitter(self, index: int) -> Emitter:
        def emit(event: Event) -> None:
            data = event.data or {}
            done, total = data.get("done"), data.get("total")
            if event.kind != "progress" or not isinstance(done, int) or not isinstance(total, int):
                self._say(event)
                return
            if total > 0:
                self._sizes[index] = total
            overall_total = sum(self._sizes)
            overall_done = min(overall_total, sum(self._sizes[:index]) + done)
            stage = str(data.get("stage") or "install")
            sizes = (
                f"{diskspace.human_size(overall_done)} / {diskspace.human_size(overall_total)}"
            )
            self._say(
                Event(
                    "progress",
                    f"{stage}: {sizes}",
                    progress=(overall_done / overall_total) if overall_total > 0 else None,
                    data={
                        **data,
                        "done": overall_done,
                        "total": overall_total,
                        "part": index + 1,
                        "parts": len(self._sizes),
                        "package_done": done,
                        "package_total": total,
                    },
                )
            )

        return emit
