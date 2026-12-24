# SPDX-License-Identifier: GPL-3.0-or-later
"""Unpacking flushes many files at once, and always before what relies on them (#2806)."""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path

import pytest

from nadare.core import atomicfile, sevenz
from nadare.core import directdl as dd
from nadare.core.events import Cancel, Cancelled

ARCHIVE = Path(__file__).parent / "fixtures" / "sevenz" / "multiblock.7z"  # 24 files + an empty one


@pytest.fixture
def events(monkeypatch):
    """Every flush, rename and removal, in order."""
    seen: list[tuple[str, str]] = []
    real = {name: getattr(os, name) for name in ("fsync", "replace")}
    real_flush, real_remove = atomicfile.sync_filesystem, dd._remove_cache_file

    def fsync(fd):
        seen.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
        return real["fsync"](fd)

    def rename(src, dst, *args, **kwargs):
        seen.append(("replace", os.fspath(dst)))
        return real["replace"](src, dst, *args, **kwargs)

    def flush(folder):
        seen.append(("flush", os.fspath(folder)))
        return real_flush(folder)

    def remove(path):
        seen.append(("remove", os.fspath(path)))
        return real_remove(path)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", rename)
    monkeypatch.setattr(atomicfile, "sync_filesystem", flush)
    monkeypatch.setattr(dd, "_remove_cache_file", remove)
    return seen


def kinds(events) -> list[str]:
    return [kind for kind, _path in events]


def unpack(dest: Path, **kwargs) -> int:
    with open(ARCHIVE, "rb") as fh:
        return sevenz.extract(fh, dest, **kwargs)


def files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def test_many_members_share_one_flush_before_the_first_rename(tmp_path, events):
    assert unpack(tmp_path / "game") == 25
    assert kinds(events) == ["flush"] + ["replace"] * 25


def test_workers_share_the_flush_too(tmp_path, events):
    count = unpack(tmp_path / "game", workers=4, open_reader=lambda: open(ARCHIVE, "rb"))
    assert count == 25
    assert kinds(events) == ["flush"] + ["replace"] * 25


@pytest.mark.parametrize(("limit", "value"), [("_BATCH_FILES", 5), ("_BATCH_BYTES", 300_000)])
def test_a_full_batch_is_flushed_and_installed_before_the_next(
    tmp_path, events, monkeypatch, limit, value
):
    monkeypatch.setattr(atomicfile, "FLUSH_FROM", 2)
    monkeypatch.setattr(sevenz, limit, value)
    unpack(tmp_path / "game")
    order = kinds(events)
    assert order.count("replace") == 25
    assert 3 <= order.count("flush") <= 8
    assert order[0] == "flush" and order[-1] == "replace"
    assert "flush flush" not in " ".join(order)


def test_one_member_is_flushed_alone(tmp_path, events):
    unpack(tmp_path / "game", only=lambda path: path == "dir0/f00.bin")
    assert kinds(events) == ["fsync", "replace"]


def test_without_a_filesystem_flush_every_member_is_flushed(tmp_path, events, monkeypatch):
    monkeypatch.setattr(atomicfile, "sync_filesystem", lambda folder: False)
    unpack(tmp_path / "game")
    assert kinds(events) == ["fsync"] * 25 + ["replace"] * 25


def test_unpacking_to_staging_leaves_the_flush_to_the_caller(tmp_path, events):
    assert unpack(tmp_path / "staging", sync=False) == 25
    assert kinds(events) == ["replace"] * 25


def test_stop_installs_the_checked_members_and_leaves_no_staging(tmp_path, events):
    cancel = Cancel()

    def progress(done, total):
        if done > total // 2:
            cancel.cancel()

    game = tmp_path / "game"
    with pytest.raises(Cancelled):
        unpack(game, cancel=cancel, progress=progress)
    assert 5 < len(files(game)) < 25
    assert not list(game.rglob("*.nadare-new"))
    assert kinds(events)[0] == "flush" and kinds(events).count("flush") == 1


def test_a_failed_flush_installs_nothing_and_leaves_no_staging(tmp_path, monkeypatch):
    def full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(atomicfile, "sync_filesystem", lambda folder: False)
    monkeypatch.setattr(os, "fsync", full)
    game = tmp_path / "game"
    with pytest.raises(OSError, match="No space"):
        unpack(game)
    assert files(game) == set()


def packed(kind: str) -> bytes:
    if kind == "7z":
        return ARCHIVE.read_bytes()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for i in range(12):
            zf.writestr(f"dir/f{i}.bin", bytes([i]) * 1000)
    return out.getvalue()


@pytest.mark.parametrize("kind", ["7z", "zip"])
def test_the_archive_goes_only_after_files_and_record_are_on_disk(tmp_path, events, kind):
    data = packed(kind)
    archive = dd.Archive(
        name=f"game.{kind}",
        source=dd.RemoteFile(
            path=f"game.{kind}",
            url="https://x.example/a",
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        ),
        unwrap=(kind,),
    )
    game = tmp_path / "game"
    dl_dir = game / dd.DL_DIR
    dl_dir.mkdir(parents=True)
    cached = dl_dir / archive.source.path
    cached.write_bytes(data)
    dd._unpack_downloaded_archive(
        dd.Plan("G", "1", archives=(archive,)), archive, game, dl_dir, cached, [], [cached],
        None, emit=None, cancel=None, changed=None,
    )
    assert not cached.exists()
    into_game = [
        i for i, (step, path) in enumerate(events)
        if step == "replace" and dd.DL_DIR not in path and dd.STATE_DIR not in path
    ]
    record = next(i for i, (s, p) in enumerate(events) if s == "replace" and p.endswith(".done"))
    removed = events.index(("remove", str(cached)))
    flushes = [i for i, (step, _path) in enumerate(events) if step == "flush"]
    assert into_game
    assert any(i < into_game[0] for i in flushes), "contents before the first rename"
    assert any(into_game[-1] < i < record for i in flushes), "renames before the record"
    assert record < removed, "the record before the archive goes"
    assert len(flushes) == 2


def test_a_small_archive_syncs_its_own_files_and_folders_only(tmp_path, events):
    """A flush of the whole disk also waits for what other programs write there."""
    game = tmp_path / "game"
    staging = tmp_path / "staging"
    (staging / "a" / "b").mkdir(parents=True)
    (staging / "a" / "b" / "one.bin").write_bytes(b"1")
    (staging / "two.bin").write_bytes(b"2")
    archive = dd.Archive(
        name="small.zip", source=dd.RemoteFile(path="small.zip", url="https://x.example/a", size=1)
    )
    dd._merge_tree(staging, game, None)
    dd._write_done(
        dd.Plan("G", "1", archives=(archive,)), archive, game, ["a/b/one.bin", "two.bin"],
        contents_synced=True,
    )
    record = next(i for i, (s, p) in enumerate(events) if s == "replace" and p.endswith(".done"))
    renames = [i for i, (s, p) in enumerate(events[:record]) if s == "replace"]
    before = {p for s, p in events[: renames[0]] if s == "fsync"}
    after = {p for s, p in events[renames[-1]:record] if s == "fsync"}
    assert "flush" not in kinds(events)
    assert {str(staging / "a/b/one.bin"), str(staging / "two.bin")} <= before
    assert {str(game), str(game / "a"), str(game / "a/b")} <= after
    assert not {str(game / "a/b/one.bin"), str(game / "two.bin")} & after, "synced once already"


def test_members_written_straight_into_the_game_are_synced_before_the_record(tmp_path, events):
    (tmp_path / "one.bin").write_bytes(b"1")
    archive = dd.Archive(
        name="small.zip", source=dd.RemoteFile(path="small.zip", url="https://x.example/a", size=1)
    )
    dd._write_done(dd.Plan("G", "1", archives=(archive,)), archive, tmp_path, ["one.bin"])
    record = next(i for i, (s, p) in enumerate(events) if s == "replace" and p.endswith(".done"))
    assert ("fsync", str(tmp_path / "one.bin")) in events[:record]
