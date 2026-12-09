# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Ranged downloads: disk room at the join and resume across worker counts (audit 2026-11-30)."""

import os

import pytest
from test_download_speed_b28 import cdn

from nadare.core import directdl as dd
from nadare.core import download as dl
from nadare.core.events import Cancel, Cancelled


def _bytes_on_disk(folder):
    total = 0
    for entry in folder.iterdir():
        # The resume record and its temp copy (atomicfile: .<name>.<random>.tmp) are not data.
        if entry.is_file() and ".ranges.json" not in entry.name:
            total += entry.stat().st_size
    return total


def test_ranged_join_needs_at_most_one_span_of_extra_room(tmp_path, monkeypatch):
    """Joining used to write a second full copy next to the spans: 2x the file on disk."""
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 100000)
    data = bytes(range(256)) * 4096  # 1 MiB
    workers = 4
    peak = [0]
    real_fsync = os.fsync

    def watching_fsync(fd):
        real_fsync(fd)
        peak[0] = max(peak[0], _bytes_on_disk(tmp_path))

    monkeypatch.setattr(dl.os, "fsync", watching_fsync)
    with cdn({"/file": data}) as s:
        dl.download(
            s["url"] + "/file", tmp_path / "file", expected_size=len(data), range_workers=workers
        )
    assert (tmp_path / "file").read_bytes() == data
    assert not list(tmp_path.glob("file.part*"))
    span = -(-len(data) // workers)
    assert peak[0] <= len(data) + span, f"peak {peak[0]} for a {len(data)} byte file"


def test_resume_with_another_worker_count_keeps_finished_spans(tmp_path, monkeypatch):
    """A different worker count on the next run used to delete every finished span."""
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 100000)
    data = bytes(range(251)) * 16384
    cancel = Cancel()

    def stop(event):
        if "range_finished" in event.data:
            cancel.cancel()

    target = tmp_path / "file"
    with cdn({"/file": data}) as s:
        with pytest.raises(Cancelled):
            dl.download(
                s["url"] + "/file",
                target,
                expected_size=len(data),
                range_workers=4,
                cancel=cancel,
                emit=stop,
            )
        finished = list(tmp_path.glob("file.part-*.done"))
        assert finished
        kept = sum(p.stat().st_size for p in finished)
        before = len(s["requests"])
        dl.download(s["url"] + "/file", target, expected_size=len(data), range_workers=5)
        fetched = 0
        for _path, header in s["requests"][before:]:
            if header and header != "bytes=0-0":
                first, last = header.removeprefix("bytes=").split("-")
                fetched += int(last) - int(first) + 1
    assert target.read_bytes() == data
    assert not list(tmp_path.glob("file.part*"))
    assert fetched <= len(data) - kept, f"fetched {fetched} again, {kept} were already here"


def test_preflight_leaves_room_for_the_join(tmp_path, monkeypatch):
    """The free-space check asked for the file size alone; the join needs one span more."""
    from nadare.core import diskspace
    from nadare.core.backends import BackendError

    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 1000)
    size = 1 << 20
    seen: list[int] = []

    def fake_check(path, needed, margin=0.05):
        seen.append(needed)
        raise BackendError("no room", code=4)

    monkeypatch.setattr(diskspace, "check_space", fake_check)
    plan = dd.Plan("T", "1", files=(dd.RemoteFile("big", "http://127.0.0.1:9/big", size),))
    with pytest.raises(BackendError, match="no room"):
        dd.sync(plan, tmp_path)
    assert len(seen) == 1
    assert size < seen[0] <= size + size // 2


def test_small_files_need_no_join_room(tmp_path, monkeypatch):
    from nadare.core import diskspace
    from nadare.core.backends import BackendError

    seen: list[int] = []

    def fake_check(path, needed, margin=0.05):
        seen.append(needed)
        raise BackendError("no room", code=4)

    monkeypatch.setattr(diskspace, "check_space", fake_check)
    plan = dd.Plan("T", "1", files=(dd.RemoteFile("a", "http://127.0.0.1:9/a", 100),))
    with pytest.raises(BackendError, match="no room"):
        dd.sync(plan, tmp_path)
    assert seen == [100]


def _stop_at_join(cancel):
    def emit(event):
        if (event.data or {}).get("stage") == "verify":
            cancel.cancel()

    return emit


def test_stop_during_the_join_keeps_what_is_joined(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 100000)
    data = bytes(range(253)) * 8192
    cancel = Cancel()
    target = tmp_path / "file"
    with cdn({"/file": data}) as s:
        with pytest.raises(Cancelled):
            dl.download(
                s["url"] + "/file", target, expected_size=len(data), range_workers=4,
                cancel=cancel, emit=_stop_at_join(cancel),
            )
        assert (tmp_path / "file.part").exists()
        assert not (tmp_path / "file.part-0.done").exists()  # it became the part file
        before = len(s["requests"])
        dl.download(s["url"] + "/file", target, expected_size=len(data), range_workers=4)
        spans = [h for _p, h in s["requests"][before:] if h and h != "bytes=0-0"]
    assert spans == []
    assert target.read_bytes() == data
    assert not list(tmp_path.glob("file.part*"))


def test_a_short_part_file_does_not_count_as_joined(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 100000)
    data = bytes(range(253)) * 8192
    cancel = Cancel()
    target = tmp_path / "file"
    with cdn({"/file": data}) as s:
        with pytest.raises(Cancelled):
            dl.download(
                s["url"] + "/file", target, expected_size=len(data), range_workers=4,
                cancel=cancel, emit=_stop_at_join(cancel),
            )
        part = tmp_path / "file.part"
        part.write_bytes(part.read_bytes()[:100])  # lost after a crash
        dl.download(s["url"] + "/file", target, expected_size=len(data), range_workers=4)
    assert target.read_bytes() == data
    assert not list(tmp_path.glob("file.part*"))


def test_a_long_part_file_is_cut_back_to_what_is_joined(tmp_path, monkeypatch):
    """A crash after an append but before the state write leaves extra bytes: cut, not kept."""
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 100000)
    data = bytes(range(253)) * 8192
    cancel = Cancel()
    target = tmp_path / "file"
    with cdn({"/file": data}) as s:
        with pytest.raises(Cancelled):
            dl.download(
                s["url"] + "/file", target, expected_size=len(data), range_workers=4,
                cancel=cancel, emit=_stop_at_join(cancel),
            )
        with open(tmp_path / "file.part", "ab") as part:
            part.write((tmp_path / "file.part-1.done").read_bytes())
        before = len(s["requests"])
        dl.download(s["url"] + "/file", target, expected_size=len(data), range_workers=4)
        spans = [h for _p, h in s["requests"][before:] if h and h != "bytes=0-0"]
    assert spans == []
    assert target.read_bytes() == data


def test_stop_between_appended_spans_keeps_them(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 100000)
    data = bytes(range(253)) * 8192
    cancel = Cancel()
    target = tmp_path / "file"
    joining = [False]
    syncs = [0]
    real_fsync = os.fsync

    def emit(event):
        if (event.data or {}).get("stage") == "verify":
            joining[0] = True

    def fsync(fd):
        real_fsync(fd)
        if joining[0]:
            syncs[0] += 1
            if syncs[0] == 2:  # spans 1 and 2 are in the part file
                cancel.cancel()

    with cdn({"/file": data}) as s:
        monkeypatch.setattr(dl.os, "fsync", fsync)
        with pytest.raises(Cancelled):
            dl.download(
                s["url"] + "/file", target, expected_size=len(data), range_workers=4,
                cancel=cancel, emit=emit,
            )
        monkeypatch.setattr(dl.os, "fsync", real_fsync)
        assert not (tmp_path / "file.part-1.done").exists()
        before = len(s["requests"])
        dl.download(s["url"] + "/file", target, expected_size=len(data), range_workers=4)
        spans = [h for _p, h in s["requests"][before:] if h and h != "bytes=0-0"]
    assert spans == []
    assert target.read_bytes() == data
