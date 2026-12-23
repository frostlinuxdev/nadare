# SPDX-License-Identifier: GPL-3.0-or-later
"""#2281 item 3: an update checks free space for all of its loose files before it starts."""

from __future__ import annotations

import hashlib
import threading
import time

import pytest

from nadare.core import directdl as dd
from nadare.core import diskspace
from nadare.core.backends import BackendError

MB = 1024 * 1024


def _rf(name: str, size: int, data: bytes | None = None) -> dd.RemoteFile:
    md5 = hashlib.md5(data or name.encode()).hexdigest()  # noqa: S324 - test fixture
    return dd.RemoteFile(path=f"data/{name}", url=f"https://cdn.example/{name}", size=size, md5=md5)


@pytest.fixture
def fetched(monkeypatch):
    calls: list[str] = []

    def fake_download(rf, target, **_kwargs):
        calls.append(rf.path)
        raise AssertionError("no download may start")

    monkeypatch.setattr(dd, "_download_remote", fake_download)
    return calls


def test_a_too_large_update_stops_before_any_download(tmp_path, monkeypatch, fetched):
    plan = dd.Plan(
        game_tag="t", version="2", files=(_rf("a", 60 * MB), _rf("b", 60 * MB)), exe="game.exe"
    )
    # Each file fits on its own; both together do not.
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 100 * MB)
    with pytest.raises(BackendError) as info:
        dd.sync(plan, tmp_path, verify=False)
    assert info.value.code == 4
    assert "Not enough disk space" in str(info.value)
    assert fetched == []


def test_space_needed_counts_growth_parts_and_swaps(tmp_path):
    new = _rf("new", 50 * MB)
    resumed = _rf("resumed", 40 * MB)
    grown = _rf("grown", 30 * MB)
    shrunk = _rf("shrunk", 10 * MB)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "resumed.part").write_bytes(b"x" * (15 * MB))
    (tmp_path / "data" / "grown").write_bytes(b"x" * (20 * MB))
    (tmp_path / "data" / "shrunk").write_bytes(b"x" * (12 * MB))
    need = dd._loose_space_needed([new, resumed, grown, shrunk], tmp_path, None, workers=1)
    # 50 new + 25 left of resumed + 10 growth of grown + 0 for shrunk,
    # plus one worker's replacement (the largest: 30) held next to the old copy.
    assert need == (50 + 25 + 10 + 30) * MB
    need4 = dd._loose_space_needed([new, resumed, grown, shrunk], tmp_path, None, workers=4)
    assert need4 == (50 + 25 + 10 + 30 + 10) * MB


def test_a_predownloaded_file_needs_no_new_space(tmp_path):
    cache = tmp_path / "cache"
    rf = _rf("big", 80 * MB)
    cached = dd.cached_file(cache, rf)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"")
    root = tmp_path / "game"
    root.mkdir()
    assert dd._loose_space_needed([rf], root, cache, workers=4) == 0


def test_a_tight_disk_downloads_fewer_files_at_once(tmp_path, monkeypatch):
    """Each parallel replacement keeps an old copy: with little room, replace fewer at a time."""
    files = tuple(_rf(f"f{i}", 10 * MB) for i in range(4))
    (tmp_path / "data").mkdir()
    for rf in files:
        with open(tmp_path / rf.path, "wb") as out:
            out.truncate(10 * MB - 1)
    monkeypatch.setattr(dd.download_module, "join_room", lambda *_a: 0)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 25 * MB)
    guard, now, most, calls = threading.Lock(), [0], [0], []

    def fake_download(rf, target, **_kwargs):
        with guard:
            calls.append(rf.path)
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.05)
        with guard:
            now[0] -= 1

    monkeypatch.setattr(dd, "_download_remote", fake_download)
    dd.sync(dd.Plan(game_tag="g", version="2", files=files), tmp_path, workers=4)
    assert sorted(calls) == [rf.path for rf in files]
    assert most[0] == 2
