# SPDX-License-Identifier: GPL-3.0-or-later
"""#2126: Duet Night Abyss counts its incremental ``.hdiff`` as a patch in the update receipt.

A 1.6 -> 1.8 update downloads one ``v16001_to_v18001.hdiff`` and nothing else. That archive
is the patch: the receipt must say "patches 5.2 GiB, whole files 0 B", not "patches 0 B,
whole files 5.2 GiB". A full client diff (``full_<build>.hdiff``) is a whole download, and a
plan with both kinds of download splits by each one's size.
"""

from __future__ import annotations

from _backend_helpers import make_context
from test_1252_receipt import _backend

from nadare.backends.direct import DnaBackend
from nadare.core import directdl as dd
from nadare.core.diskspace import human_size

GiB = 2**30
DELTA = 5_637_144_576  # 5.25 GiB, the size of the real 1.6 -> 1.8 archive
WHOLE = 3 * GiB


def _remote(name: str, size: int) -> dd.RemoteFile:
    return dd.RemoteFile(name, f"https://cdn.example/{name}", size)


def _delta_archive(size: int = DELTA) -> dd.Archive:
    return dd.Archive(
        "v16001_to_v18001.hdiff",
        _remote("v16001_to_v18001.hdiff", size),
        unwrap=("hdiff-delta",),
        slot="client",
        installed_size=31 * GiB,
    )


def _full_archive(size: int) -> dd.Archive:
    return dd.Archive(
        "full_18001.hdiff",
        _remote("full_18001.hdiff", size),
        unwrap=("hdiff",),
        slot="client",
        installed_size=31 * GiB,
    )


def _receipt(tmp_path, monkeypatch, plan: dd.Plan, *, fetched: int) -> str:
    """Run one DNA update whose sync reports ``fetched`` bytes, and return its receipt line."""
    ctx = make_context(tmp_path, "direct-dna", {})
    events = []
    ctx.emit = events.append
    backend = DnaBackend(ctx)
    root = backend.install_dir()
    root.mkdir(parents=True)
    (root / "EM.exe").write_bytes(b"MZ")
    backend._write_version_file("1.6 (16001)", "dna")
    backend._load_manifest = lambda: plan

    def sync(plan, dest, *, emit=None, **kwargs):
        return dd.SyncSummary(downloaded=1, skipped=0, fetched_bytes=fetched)

    monkeypatch.setattr(dd, "sync", sync)
    backend._sync_direct()
    lines = [e.message for e in events if e.kind == "log" and "update 1.6 (16001)" in e.message]
    assert len(lines) == 1, [e.message for e in events]
    return lines[0]


def _incremental_plan(archives, files=()) -> dd.Plan:
    return dd.Plan(
        "dna",
        "1.8 (18001)",
        archives=tuple(archives),
        files=tuple(files),
        exe="EM.exe",
        extra={"incremental": True, "installed_size": 31 * GiB},
    )


def test_an_incremental_hdiff_is_counted_as_a_patch(tmp_path, monkeypatch):
    plan = _incremental_plan([_delta_archive()])
    line = _receipt(tmp_path, monkeypatch, plan, fetched=DELTA)
    assert f"patches {human_size(DELTA)}, whole files 0 B" in line, line


def test_a_full_diff_stays_a_whole_file_download(tmp_path, monkeypatch):
    plan = dd.Plan(
        "dna",
        "1.8 (18001)",
        archives=(_full_archive(WHOLE),),
        exe="EM.exe",
        extra={"installed_size": 31 * GiB},
    )
    line = _receipt(tmp_path, monkeypatch, plan, fetched=WHOLE)
    assert f"patches 0 B, whole files {human_size(WHOLE)}" in line, line


def test_a_plan_with_both_splits_patch_and_whole_bytes(tmp_path, monkeypatch):
    loose = dd.RemoteFile("EM/extra.pak", "https://cdn.example/extra.pak", WHOLE)
    plan = _incremental_plan([_delta_archive()], files=[loose])
    line = _receipt(tmp_path, monkeypatch, plan, fetched=DELTA + WHOLE)
    assert f"patches {human_size(DELTA)}, whole files {human_size(WHOLE)}" in line, line


def test_a_resumed_patch_counts_only_the_bytes_it_fetched(tmp_path, monkeypatch):
    """A half-downloaded archive is resumed: the receipt says what crossed the wire (#1830)."""
    plan = _incremental_plan([_delta_archive()])
    line = _receipt(tmp_path, monkeypatch, plan, fetched=DELTA // 3)
    assert f"patches {human_size(DELTA // 3)}, whole files 0 B" in line, line


def test_a_game_without_a_delta_archive_keeps_its_whole_files_whole(tmp_path, monkeypatch):
    """The shared receipt split changes nothing for a game whose sync downloads whole files."""
    backend, events = _backend(tmp_path, monkeypatch, downloaded=5 * 10**9, publisher=0)
    backend._sync_direct()
    lines = [e.message for e in events if e.kind == "log" and "update 3.7.2" in e.message]
    assert lines, [e.message for e in events]
    assert f"patches 0 B, whole files {human_size(5 * 10**9)}" in lines[0], lines[0]


def test_no_receipt_when_the_version_did_not_change(tmp_path, monkeypatch):
    ctx = make_context(tmp_path, "direct-dna", {})
    events = []
    ctx.emit = events.append
    backend = DnaBackend(ctx)
    root = backend.install_dir()
    root.mkdir(parents=True)
    (root / "EM.exe").write_bytes(b"MZ")
    backend._write_version_file("1.8 (18001)", "dna")
    plan = _incremental_plan([_delta_archive()])
    backend._load_manifest = lambda: plan
    monkeypatch.setattr(
        dd,
        "sync",
        lambda *a, **kw: dd.SyncSummary(downloaded=1, skipped=0, fetched_bytes=DELTA),
    )
    backend._sync_direct()
    assert not any("update " in e.message for e in events if e.kind == "log"), events
