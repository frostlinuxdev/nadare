# SPDX-License-Identifier: GPL-3.0-or-later
"""#1938: Sophon verifies manifest checksum/size and retries damaged manifests."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

zstandard = pytest.importorskip("zstandard")

from test_sophon import (  # noqa: E402
    BRANCHES,
    BUILD,
    FIXTURES,
    Build,
    FakeFetch,
    hsr_fetch,
    md5,
)
from test_sophon import servers as servers  # noqa: E402,F401,PLC0414

from nadare.core import directdl as dd  # noqa: E402
from nadare.core import download as download_module  # noqa: E402
from nadare.core import sophon  # noqa: E402
from nadare.core.events import Cancel, Cancelled  # noqa: E402
from nadare.core.sources import hoyo  # noqa: E402


class _ScriptedObjects(dict):
    """Serve a sequence of bodies for selected paths (the last one repeats)."""

    def __init__(self, base: dict[str, bytes], sequences: dict[str, list[bytes]]):
        super().__init__(base)
        self._sequences = {k: list(v) for k, v in sequences.items()}

    def get(self, key, default=None):
        seq = self._sequences.get(key)
        if seq is not None:
            return seq.pop(0) if len(seq) > 1 else seq[0]
        return super().get(key, default)


def _manifest_fetches(server) -> int:
    return sum(1 for r in server.requests if r == "/manifests/m1")


def _unpacked_md5(body: bytes) -> str:
    """HoYo's manifest ``checksum`` is the MD5 of the unpacked manifest (checked against a real
    HSR manifest, 2026-11-30: the compressed bytes hash differently)."""
    import zstandard

    return md5(zstandard.ZstdDecompressor().stream_reader(body).read())


def _plan(pkg: sophon.SophonPackage) -> dd.Plan:
    return dd.Plan("T", "1", sophon=(pkg,))


# ---- 1. hoyo.py carries manifest checksum and compressed size --------------------------------


def test_hoyo_carries_manifest_checksum_and_compressed_size():
    plan = hoyo.resolve("hkrpg_global", hsr_fetch())
    game, audio = plan.sophon
    assert game.manifest_md5 == "65fc23eec5dce74324cada65dc595341"
    assert game.manifest_size == 7484314
    assert audio.manifest_md5 == "0a8cc982b96c8e836fa69aeee0fb3941"
    assert audio.manifest_size == 1021645


def test_hoyo_allows_missing_manifest_checksum_and_compressed_size():
    build = json.loads((FIXTURES / "hoyo_getBuild_hsr.json").read_bytes())
    for entry in build["data"]["manifests"]:
        entry["manifest"].pop("checksum", None)
        entry["manifest"].pop("compressed_size", None)
    fetch = FakeFetch(
        {
            BRANCHES: (FIXTURES / "hoyo_getGameBranches_hsr.json").read_bytes(),
            BUILD: json.dumps(build).encode(),
        }
    )
    game, audio = hoyo.resolve("hkrpg_global", fetch).sophon
    assert game.manifest_md5 == ""
    assert game.manifest_size is None
    assert audio.manifest_md5 == ""
    assert audio.manifest_size is None


def test_hoyo_rejects_invalid_manifest_checksum_or_compressed_size():
    cases = [("checksum", 12345), ("compressed_size", "-1"), ("compressed_size", True)]
    for field, bad_value in cases:
        build = json.loads((FIXTURES / "hoyo_getBuild_hsr.json").read_bytes())
        build["data"]["manifests"][0]["manifest"][field] = bad_value
        fetch = FakeFetch(
            {
                BRANCHES: (FIXTURES / "hoyo_getGameBranches_hsr.json").read_bytes(),
                BUILD: json.dumps(build).encode(),
            }
        )
        with pytest.raises(dd.DirectError):
            hoyo.resolve("hkrpg_global", fetch)


# ---- 2. Retry on truncated zstd, wrong md5, wrong size, corrupt protobuf ---------------------


def test_truncated_zstd_manifest_then_good_succeeds_after_retry(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"hello" * 40}, chunk_size=100)
    good = build.objects["/manifests/m1"]
    truncated = good[: len(good) // 2]
    build.objects = _ScriptedObjects(build.objects, {"/manifests/m1": [truncated, good]})
    srv = servers(build)

    waits: list[float] = []
    monkeypatch.setattr(download_module, "wait", lambda s, c: waits.append(s))

    # No checksum/size set: truncation alone must still trigger a retry.
    pkg = build.package()
    dd.sync(_plan(pkg), tmp_path, workers=1)

    assert (tmp_path / "a.bin").read_bytes() == b"hello" * 40
    assert _manifest_fetches(srv) == 2
    assert len(waits) == 1 and waits[0] > 0


def test_wrong_md5_three_times_fails_with_direct_error_after_three_fetches(
    servers, tmp_path, monkeypatch
):
    build = Build({"a.bin": b"alpha" * 40}, chunk_size=100)
    srv = servers(build)

    waits: list[float] = []
    monkeypatch.setattr(download_module, "wait", lambda s, c: waits.append(s))

    pkg = replace(build.package(), manifest_md5="0" * 32)
    with pytest.raises(dd.DirectError, match=r"damaged in transit"):
        dd.sync(_plan(pkg), tmp_path, workers=1)

    assert _manifest_fetches(srv) == 3
    assert len(waits) == 2 and all(w > 0 for w in waits)


def test_missing_checksum_does_one_fetch_with_no_md5_check(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"ok" * 40}, chunk_size=100)
    srv = servers(build)
    pkg = build.package()
    assert pkg.manifest_md5 == "" and pkg.manifest_size is None

    def no_md5(*_args, **_kwargs):
        raise AssertionError("hashlib.md5 should not be called when manifest_md5 is empty")

    # Replace the module only for sophon, not the stdlib hashlib every other import sees.
    fake_hashlib = SimpleNamespace(md5=no_md5)
    monkeypatch.setattr(sophon, "hashlib", fake_hashlib)
    pool = download_module.HttpClientPool()
    try:
        files = sophon._load_manifest(pool, pkg)
    finally:
        pool.close()

    assert [f.path for f in files] == ["a.bin"]
    assert _manifest_fetches(srv) == 1


def test_size_mismatch_retries_then_fails_after_three_fetches(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"size-check" * 20}, chunk_size=100)
    good = build.objects["/manifests/m1"]
    bad_size = good + b"extra"
    build.objects = _ScriptedObjects(build.objects, {"/manifests/m1": [bad_size, good]})
    srv = servers(build)

    waits: list[float] = []
    monkeypatch.setattr(download_module, "wait", lambda s, c: waits.append(s))

    pkg = replace(build.package(), manifest_md5=_unpacked_md5(good), manifest_size=len(good))
    dd.sync(_plan(pkg), tmp_path, workers=1)
    assert (tmp_path / "a.bin").read_bytes() == b"size-check" * 20
    assert _manifest_fetches(srv) == 2

    # Persistent size mismatch fails after exactly 3 fetches without decompressing.
    build2 = Build({"a.bin": b"size-fail" * 20}, chunk_size=100)
    srv2 = servers(build2)
    waits.clear()

    def must_not_decompress(*_args, **_kwargs):
        raise AssertionError("_unzstd must not run when manifest size mismatches")

    monkeypatch.setattr(sophon, "_unzstd", must_not_decompress)
    pkg2 = replace(build2.package(), manifest_size=len(build2.objects["/manifests/m1"]) + 10)
    with pytest.raises(dd.DirectError, match=r"damaged in transit"):
        dd.sync(_plan(pkg2), tmp_path / "second", workers=1)
    assert _manifest_fetches(srv2) == 3
    assert len(waits) == 2


def test_corrupt_protobuf_manifest_retries_and_fails_after_three(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"proto" * 40}, chunk_size=100)
    good = build.objects["/manifests/m1"]
    bad_proto = zstandard.ZstdCompressor().compress(build.manifest_raw[:-3])
    build.objects = _ScriptedObjects(build.objects, {"/manifests/m1": [bad_proto, good]})
    srv = servers(build)

    waits: list[float] = []
    monkeypatch.setattr(download_module, "wait", lambda s, c: waits.append(s))

    dd.sync(_plan(build.package()), tmp_path, workers=1)
    assert (tmp_path / "a.bin").read_bytes() == b"proto" * 40
    assert _manifest_fetches(srv) == 2

    # Persistent protobuf corruption fails with damaged in transit after 3 fetches.
    build2 = Build({"a.bin": b"proto" * 40}, chunk_size=100)
    build2.objects["/manifests/m1"] = bad_proto
    srv2 = servers(build2)
    waits.clear()
    with pytest.raises(dd.DirectError, match=r"damaged in transit"):
        dd.sync(_plan(build2.package()), tmp_path / "second", workers=1)
    assert _manifest_fetches(srv2) == 3
    assert len(waits) == 2


def test_manifest_retry_respects_cancel_during_backoff(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"cancel" * 40}, chunk_size=100)
    srv = servers(build)
    cancel = Cancel()
    real_wait = download_module.wait

    def cancel_on_wait(_seconds, token):
        # The retry must hand its cancel token to the backoff, or a cancelled install
        # still sleeps out the whole delay.
        assert token is cancel
        cancel.cancel()
        real_wait(0.01, token)

    monkeypatch.setattr(download_module, "wait", cancel_on_wait)
    pkg = replace(build.package(), manifest_md5="0" * 32)
    with pytest.raises(Cancelled):
        dd.sync(_plan(pkg), tmp_path, cancel=cancel, workers=1)
    assert _manifest_fetches(srv) == 1


def test_manifest_size_limits_stay_enforced(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"limit" * 40}, chunk_size=100)
    good = build.objects["/manifests/m1"]
    srv = servers(build)

    waits: list[float] = []
    monkeypatch.setattr(download_module, "wait", lambda s, c: waits.append(s))
    monkeypatch.setattr(sophon, "_MAX_MANIFEST_UNPACKED", 16)

    pkg = replace(build.package(), manifest_md5=_unpacked_md5(good), manifest_size=len(good))
    with pytest.raises(dd.DirectError, match="larger"):
        dd.sync(_plan(pkg), tmp_path, workers=1)
    assert _manifest_fetches(srv) == 1
    assert waits == []


def test_corrupt_zstd_frame_retries_and_fails_after_three(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"zstd-bad" * 20}, chunk_size=100)
    build.objects["/manifests/m1"] = b"not a zstd frame at all"
    srv = servers(build)

    waits: list[float] = []
    monkeypatch.setattr(download_module, "wait", lambda s, c: waits.append(s))

    with pytest.raises(dd.DirectError, match=r"damaged in transit"):
        dd.sync(_plan(build.package()), tmp_path, workers=1)
    assert _manifest_fetches(srv) == 3
    assert len(waits) == 2


def test_compressed_manifest_limit_is_still_enforced(servers, tmp_path, monkeypatch):
    build = Build({"a.bin": b"cap" * 40}, chunk_size=100)
    good = build.objects["/manifests/m1"]
    srv = servers(build)

    monkeypatch.setattr(
        sophon, "time", SimpleNamespace(sleep=lambda _s: None, monotonic=sophon.time.monotonic)
    )
    monkeypatch.setattr(sophon, "_MAX_MANIFEST_BYTES", 16)

    pkg = replace(build.package(), manifest_md5=_unpacked_md5(good), manifest_size=len(good))
    with pytest.raises(dd.DirectError, match="too large"):
        dd.sync(_plan(pkg), tmp_path, workers=1)
    assert _manifest_fetches(srv) == sophon._ATTEMPTS



def test_the_checksum_is_of_the_unpacked_manifest_not_the_download(servers, tmp_path, monkeypatch):
    """A real HoYo checksum (MD5 of the unpacked bytes) passes on the first fetch; a hash of the
    compressed bytes is not what HoYo sends and must not be what Nadare compares."""
    build = Build({"a.bin": b"real-sum" * 30}, chunk_size=100)
    good = build.objects["/manifests/m1"]
    srv = servers(build)
    monkeypatch.setattr(download_module, "wait", lambda s, c: None)

    pkg = replace(
        build.package(), manifest_md5=_unpacked_md5(good).upper(), manifest_size=len(good)
    )
    dd.sync(_plan(pkg), tmp_path, workers=1)
    assert (tmp_path / "a.bin").read_bytes() == b"real-sum" * 30
    assert _manifest_fetches(srv) == 1

    build2 = Build({"a.bin": b"wrong-sum" * 30}, chunk_size=100)
    servers(build2)
    pkg2 = replace(build2.package(), manifest_md5=md5(build2.objects["/manifests/m1"]))
    with pytest.raises(dd.DirectError, match=r"damaged in transit"):
        dd.sync(_plan(pkg2), tmp_path / "second", workers=1)
