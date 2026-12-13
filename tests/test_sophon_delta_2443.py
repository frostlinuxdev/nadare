# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline Sophon updates with real manifests, compression, patching and receipts."""

from dataclasses import replace
from pathlib import Path

import pytest
from test_sophon import Build, md5, zstandard
from test_sophon_ldiff_1937 import (
    GAME_OLD,
    KEEP,
    P_SMALL,
    S_NEW,
    S_OLD,
    _blob_requests,
    _install_old,
    _lookup,
    _patch_build,
)
from test_sophon_ldiff_1937 import (
    offline as offline,
)

from nadare.core import directdl, diskspace, download, hpatch, sophon, sophon_ldiff
from nadare.core.backends import BackendError
from nadare.core.events import Cancelled

PATCH = ("a", S_NEW, P_SMALL, "a", S_OLD)


def _game(serve, root, items=(PATCH,), *, old=None, extra=None):
    _install_old(serve, root, old if old is not None else {"a": S_OLD})
    build = Build({**{item[0]: item[1] for item in items}, **(extra or {})})
    serve(build)
    # Separate blobs make even one unnecessary patch download observable.
    parts = []
    for item in items:
        source = _patch_build(build, [item], blob_id=item[0])
        parts.append(zstandard.ZstdDecompressor().decompress(build.objects["/patch/pm"]))
    manifest = b"".join(parts)
    build.objects["/patch/pm"] = zstandard.ZstdCompressor().compress(manifest)
    lookup = _lookup(replace(source, manifest_md5=md5(manifest)))
    pkg = replace(build.package("gi-1.1.0"), supersedes=GAME_OLD, patch=lookup)
    return build, directdl.Plan("gi", "1.1.0", sophon=(pkg,))


def _scratch(root):
    return root / sophon.STATE_DIR / sophon_ldiff.LDIFF_DIR


def test_mixed_update_and_receipt(offline, tmp_path):
    root = tmp_path / "game"
    cache = tmp_path / "cache"
    prefix = b"x" * 100
    voice = prefix + b"new audio"
    cached = ("voice", voice, voice, "", b"")
    absent = ("missing", b"download", P_SMALL, "gone", S_OLD)
    build, plan = _game(
        offline,
        root,
        [PATCH, cached, absent],
        old={"a": S_OLD, "voice": prefix + b"old", "keep": KEEP},
        extra={"keep": KEEP},
    )
    pre = Build({"voice": voice})
    offline(pre)
    assert sophon.predownload_package(pre.package(), root, cache) > 0
    assert len(pre.chunk_requests()) == 1
    result = directdl.sync(plan, root, chunk_cache=cache)
    assert _blob_requests(build) == ["/diffs/a"]
    chunk = next(k for k in build.objects if k.endswith(md5(b"download")))
    assert build.chunk_requests() == [chunk]
    assert result.fetched_bytes == len(P_SMALL) + len(build.objects[chunk])
    for path, data in build.files.items():
        assert md5((root / path).read_bytes()) == md5(data)
    build.server.requests.clear()
    assert directdl.sync(plan, root, chunk_cache=cache).fetched_bytes == 0
    assert not _blob_requests(build) and not build.chunk_requests()


def test_cancel_reuses_verified_blob_and_charges_only_missing_space(offline, tmp_path, monkeypatch):
    build, plan = _game(offline, tmp_path)
    with monkeypatch.context() as patch:

        def stop(*args, **kwargs):
            raise Cancelled()

        patch.setattr(sophon_ldiff, "_build", stop)
        with pytest.raises(Cancelled):
            directdl.sync(plan, tmp_path)
    assert _blob_requests(build) == ["/diffs/a"]
    assert (tmp_path / "a").read_bytes() == S_OLD
    asked = []

    def limited(path, amount):
        asked.append(amount)
        if amount > len(S_NEW) + len(P_SMALL):
            raise BackendError("not enough space")

    monkeypatch.setattr(diskspace, "check_space", limited)
    result = directdl.sync(plan, tmp_path)
    assert asked == [len(S_NEW) + len(P_SMALL)]
    assert not build.chunk_requests() and _blob_requests(build) == ["/diffs/a"]
    assert result.fetched_bytes == 0
    assert (tmp_path / "a").read_bytes() == S_NEW


@pytest.mark.parametrize("reason", ["space", "newer", "cache"])
def test_unused_blobs_gone_before_chunk_space_check(offline, tmp_path, monkeypatch, reason):
    root = tmp_path / "game"
    build, plan = _game(offline, root)
    folder = _scratch(root)
    folder.mkdir()
    (folder / "a").write_bytes(P_SMALL)
    cache = tmp_path / "cache"
    if reason == "newer":
        plan = replace(plan, sophon=(replace(plan.sophon[0], name="gi-1.2.0", patch=None),))
    if reason == "cache":
        sophon.predownload_package(plan.sophon[0], root, cache)
        build.server.requests.clear()

    def check(path, amount):
        if path == folder:
            raise BackendError("not enough space")
        assert not folder.exists()

    monkeypatch.setattr(diskspace, "check_space", check)
    directdl.sync(plan, root, chunk_cache=cache)
    assert (root / "a").read_bytes() == S_NEW
    assert not _blob_requests(build)
    if reason == "cache":
        assert not plan.sophon[0].patch.calls and not build.chunk_requests()


def test_hard_stop_cleans_only_owned_output_before_check(offline, tmp_path, monkeypatch):
    _, plan = _game(offline, tmp_path)
    unrelated = tmp_path / "a.nadare-new.abcdefgh.part"
    unrelated.write_bytes(b"mine")
    orphans = []
    with monkeypatch.context() as patch:

        def crash(out, block):
            out._handle.write(block)
            out._handle.close()
            orphans.append(out.temp)
            raise Cancelled()

        patch.setattr(hpatch._Output, "write", crash)
        patch.setattr(hpatch._Output, "close", lambda out: None)  # simulate a lost finally
        with pytest.raises(Cancelled):
            directdl.sync(plan, tmp_path)
    assert orphans[0].stat().st_size > 0

    def check(path, amount):
        assert not orphans[0].exists()
        assert unrelated.read_bytes() == b"mine"

    monkeypatch.setattr(diskspace, "check_space", check)
    directdl.sync(plan, tmp_path)
    assert unrelated.read_bytes() == b"mine"
    assert (tmp_path / "a").read_bytes() == S_NEW


def test_blocked_diff_folder_leaves_file_and_uses_chunks(offline, tmp_path):
    build, plan = _game(offline, tmp_path)
    _scratch(tmp_path).write_bytes(b"keep")
    summary = directdl.sync(plan, tmp_path)
    assert _scratch(tmp_path).read_bytes() == b"keep"
    assert not _blob_requests(build) and build.chunk_requests()
    assert summary.fetched_bytes == sum(len(build.objects[k]) for k in build.chunk_requests())
    assert (tmp_path / "a").read_bytes() == S_NEW


@pytest.mark.parametrize("error", [OSError, RuntimeError])
def test_failed_second_placement_keeps_first_and_frees_stage(offline, tmp_path, monkeypatch, error):
    build, plan = _game(offline, tmp_path, [PATCH, ("b", b"new", b"new", "", b"")])
    move = sophon_ldiff.os.replace
    failed = []

    def replace_once(src, dst):
        if Path(dst) == tmp_path / "b" and not failed:
            failed.append(dst)
            raise error("temporary failure")
        move(src, dst)

    def check(path, amount):
        if failed:
            assert not (tmp_path / "b.nadare-new").exists()
            assert not _scratch(tmp_path).exists()

    monkeypatch.setattr(sophon_ldiff.os, "replace", replace_once)
    monkeypatch.setattr(diskspace, "check_space", check)
    directdl.sync(plan, tmp_path)
    assert failed and len(build.chunk_requests()) == 1
    assert (tmp_path / "a").read_bytes() == S_NEW
    assert (tmp_path / "b").read_bytes() == b"new"


@pytest.mark.parametrize("kind", ["header", "HDIFF13", "HDIFFSF20"])
def test_oversized_patch_never_writes_output(offline, tmp_path, monkeypatch, kind):
    # Both tiny streams claim a one-byte output, then try to copy two old bytes.
    if kind == "HDIFF13":
        piece = b"HDIFF13&\0" + bytes([1, 2, 1, 3, 0, 1, 0, 0, 0, 0, 0, 0, 0, 2, 1])
    elif kind == "HDIFFSF20":
        piece = b"HDIFFSF20&\0" + bytes([1, 2, 1, 4, 6, 0, 3, 1, 0, 0, 2, 2])
    else:
        piece = P_SMALL
    old = S_OLD if kind == "header" else b"ab"
    build, plan = _game(offline, tmp_path, [("a", b"z", piece, "a", old)], old={"a": old})
    writes = []

    def track(out, block):
        writes.append(len(block))
        raise hpatch.HPatchError("unexpected write")

    monkeypatch.setattr(hpatch._Output, "write", track)
    directdl.sync(plan, tmp_path)
    assert _blob_requests(build) and build.chunk_requests()
    assert not writes
    assert (tmp_path / "a").read_bytes() == b"z"


def test_bad_retained_blob_and_bad_cache_are_not_hits(offline, tmp_path):
    root = tmp_path / "game"
    build, plan = _game(offline, root)
    cache = tmp_path / "cache"
    cache.mkdir()
    for key in build.objects:
        if key.startswith("/chunks/"):
            (cache / Path(key).name).write_bytes(b"bad")
    _scratch(root).mkdir()
    (_scratch(root) / "a").write_bytes(bytes(len(P_SMALL)))
    summary = directdl.sync(plan, root, chunk_cache=cache)
    assert _blob_requests(build) == ["/diffs/a"] and not build.chunk_requests()
    assert summary.fetched_bytes == len(P_SMALL)
    assert (root / "a").read_bytes() == S_NEW


def test_space_covers_range_join_and_stale_blob_is_pruned(offline, tmp_path, monkeypatch):
    build, plan = _game(offline, tmp_path)
    folder = _scratch(tmp_path)
    folder.mkdir()
    (folder / "previous").write_bytes(b"obsolete")
    monkeypatch.setattr(download, "join_room", lambda url, size: 10000)
    checked = []

    def check(path, amount):
        checked.append((amount, (folder / "previous").exists()))

    monkeypatch.setattr(diskspace, "check_space", check)
    directdl.sync(plan, tmp_path)
    assert checked == [(len(P_SMALL) + 10000, False)]
    assert not build.chunk_requests()


def test_locally_changed_source_skips_unusable_diff(offline, tmp_path):
    build, plan = _game(offline, tmp_path)
    (tmp_path / "a").write_bytes(bytes(len(S_OLD)))
    directdl.sync(plan, tmp_path)
    assert not _blob_requests(build) and build.chunk_requests()
    assert (tmp_path / "a").read_bytes() == S_NEW


def test_resume_counts_only_the_remaining_bytes(offline, tmp_path, monkeypatch):
    build, plan = _game(offline, tmp_path)
    folder = _scratch(tmp_path)
    folder.mkdir()
    (folder / "a.part").write_bytes(P_SMALL[:100])
    asked = []
    monkeypatch.setattr(diskspace, "check_space", lambda path, amount: asked.append(amount))
    summary = directdl.sync(plan, tmp_path)
    assert asked == [len(P_SMALL) - 100 + len(S_NEW) + len(P_SMALL)]
    assert summary.fetched_bytes == len(P_SMALL) - 100
    assert _blob_requests(build) == ["/diffs/a"] and not build.chunk_requests()
    assert (tmp_path / "a").read_bytes() == S_NEW


@pytest.mark.parametrize("add_voice", [True, False])
def test_switch_after_cancelled_audio_frees_space_for_new_voice(
    offline, tmp_path, monkeypatch, add_voice
):
    game = _install_old(offline, tmp_path, {"keep": KEEP})
    old = Build({"en": S_OLD})
    offline(old)
    sophon.sync_package(old.package("gi-1.0.0-audio-en-us"), tmp_path)
    folder = _scratch(tmp_path)
    folder.mkdir()
    (folder / "en").write_bytes(P_SMALL)
    new = Build({"ja": b"Japanese audio"})
    offline(new)
    packages = [game.package("gi-1.0.0")]
    if add_voice:
        packages.append(new.package("gi-1.0.0-audio-ja-jp"))
    plan = directdl.Plan(
        "gi",
        "1.0.0",
        sophon=tuple(packages),
        retire_sophon=r"gi-[^-/]+-audio-en-us",
    )

    def check(path, amount):
        assert not folder.exists()

    monkeypatch.setattr(diskspace, "check_space", check)
    directdl.sync(plan, tmp_path)
    assert not folder.exists()
    if add_voice:
        assert (tmp_path / "ja").read_bytes() == new.files["ja"]
    assert not (tmp_path / "en").exists()
