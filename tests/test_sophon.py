# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for nadare.core.sophon (HoYo's chunked downloads) and the HoYo source that uses it."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

zstandard = pytest.importorskip("zstandard")

from _httpserver import Server as _Server  # noqa: E402

from nadare.core import directdl as dd  # noqa: E402
from nadare.core import sophon  # noqa: E402
from nadare.core.backends import BackendError  # noqa: E402
from nadare.core.events import Cancel, Cancelled  # noqa: E402
from nadare.core.sources import hoyo  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"


# --------------------------------------------------------------- protobuf + fixture builders
def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def field_varint(num: int, value: int) -> bytes:
    return varint(num << 3) + varint(value)


def field_bytes(num: int, value: bytes | str) -> bytes:
    raw = value.encode() if isinstance(value, str) else value
    return varint((num << 3) | 2) + varint(len(raw)) + raw


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


class Build:
    """A fake Sophon build: files cut into chunks, a manifest, and a server holding both."""

    def __init__(self, files: dict[str, bytes], chunk_size: int = 100, dirs: tuple[str, ...] = ()):
        self.files = files
        self.objects: dict[str, bytes] = {}
        entries = b""
        for d in dirs:
            entries += field_bytes(1, field_bytes(1, d) + field_varint(3, 64))
        for name, data in files.items():
            chunks = b""
            for off in range(0, max(len(data), 1), chunk_size):
                part = data[off : off + chunk_size]
                if not part:
                    continue
                comp = zstandard.ZstdCompressor().compress(part)
                cname = f"{md5(part)[:16]}_{md5(part)}"
                self.objects["/chunks/" + cname] = comp
                chunks += field_bytes(
                    2,
                    field_bytes(1, cname)
                    + field_bytes(2, md5(part))
                    + field_varint(3, off)
                    + field_varint(4, len(comp))
                    + field_varint(5, len(part))
                    + field_varint(6, 12345)
                    + field_bytes(7, md5(comp)),
                )
            entries += field_bytes(
                1,
                field_bytes(1, name)
                + chunks
                + field_varint(4, len(data))
                + field_bytes(5, md5(data)),
            )
        self.manifest_raw = entries
        self.objects["/manifests/m1"] = zstandard.ZstdCompressor().compress(entries)
        self.server: _Server | None = None

    def serve(self) -> _Server:
        self.server = _Server(self.objects)
        return self.server

    def package(self, name: str = "game") -> sophon.SophonPackage:
        assert self.server is not None
        return sophon.SophonPackage(
            name=name,
            manifest_url=self.server.url + "/manifests/m1",
            chunk_url=self.server.url + "/chunks",
            manifest_id="m1",
            size=sum(len(v) for v in self.files.values()),
        )

    def chunk_requests(self) -> list[str]:
        assert self.server is not None
        return [r for r in self.server.requests if "/chunks/" in r]


@pytest.fixture
def servers():
    made: list[_Server] = []

    def make(build: Build) -> _Server:
        s = build.serve()
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def plan_for(build: Build, version: str = "1") -> dd.Plan:
    return dd.Plan("T", version, sophon=(build.package(),))


# --------------------------------------------------------------- manifest parsing
def test_parse_manifest_reads_files_chunks_and_skips_directories():
    build = Build({"a.bin": b"x" * 250, "sub/b.bin": b"y" * 40}, chunk_size=100, dirs=("sub",))
    entries = sophon.parse_manifest(build.manifest_raw)
    assert [e.path for e in entries] == ["a.bin", "sub/b.bin"]  # the directory entry is dropped
    a = entries[0]
    assert a.size == 250 and a.md5 == md5(b"x" * 250)
    assert [(c.offset, c.size) for c in a.chunks] == [(0, 100), (100, 100), (200, 50)]
    assert a.chunks[0].md5 == md5(b"x" * 100) and a.chunks[0].csize > 0


def test_parse_manifest_rejects_unsafe_paths_and_garbage():
    evil = field_bytes(
        1, field_bytes(1, "../escape") + field_varint(4, 0) + field_bytes(5, md5(b""))
    )
    with pytest.raises(sophon.SophonError):
        sophon.parse_manifest(evil)
    with pytest.raises(sophon.SophonError):
        sophon.parse_manifest(b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff")


def test_parse_manifest_rejects_a_path_listed_twice():
    one = Build({"same.bin": b"A" * 10}).manifest_raw
    two = Build({"same.bin": b"B" * 10}).manifest_raw
    with pytest.raises(sophon.SophonError, match="twice"):
        sophon.parse_manifest(one + two)


# --------------------------------------------------------------- sync through directdl
def test_fresh_install_writes_every_file_and_is_idempotent(servers, tmp_path):
    files = {"a.bin": bytes(range(256)) * 3, "sub/b.bin": b"bravo" * 70, "empty.bin": b""}
    build = Build(files, chunk_size=100)
    servers(build)
    plan = plan_for(build)
    assert dd.sync(plan, tmp_path)["downloaded"] == 1
    for name, data in files.items():
        assert (tmp_path / name).read_bytes() == data
    assert not list(tmp_path.rglob("*.part"))
    first = len(build.chunk_requests())
    assert first == 8 + 4  # 768/100 -> 8 chunks, 350/100 -> 4 chunks
    dd.sync(plan, tmp_path)
    assert len(build.chunk_requests()) == first  # nothing fetched again


def test_only_the_damaged_chunk_is_fetched_again(servers, tmp_path):
    data = b"".join(bytes([i]) * 100 for i in range(1, 6))  # five distinct 100-byte chunks
    build = Build({"f.bin": data}, chunk_size=100)
    servers(build)
    plan = plan_for(build)
    dd.sync(plan, tmp_path)
    before = len(build.chunk_requests())
    bad = bytearray(data)
    bad[250] ^= 0xFF  # inside the third chunk
    (tmp_path / "f.bin").write_bytes(bytes(bad))
    dd.sync(plan, tmp_path)
    assert (tmp_path / "f.bin").read_bytes() == data
    assert len(build.chunk_requests()) - before == 1


def test_update_reuses_unchanged_chunks_and_resizes_the_file(servers, tmp_path):
    old = b"".join(bytes([i]) * 100 for i in range(1, 5))  # 400 bytes
    new = old[:200] + b"\xaa" * 100 + old[300:] + b"\xbb" * 60  # one chunk changed, 60 added
    (tmp_path / "f.bin").write_bytes(old)
    build = Build({"f.bin": new}, chunk_size=100)
    servers(build)
    dd.sync(plan_for(build, "2"), tmp_path)
    assert (tmp_path / "f.bin").read_bytes() == new
    assert len(build.chunk_requests()) == 2  # the changed chunk and the new tail only


def test_failed_update_keeps_old_file_and_cleans_staging_file(servers, tmp_path, monkeypatch):
    old = b"old" * 100
    (tmp_path / "f.bin").write_bytes(old)
    build = Build({"f.bin": b"new" * 100}, chunk_size=100)
    servers(build)
    real_fetch = sophon._fetch_chunk
    calls = 0

    def flaky_fetch(pool, pkg, chunk, cancel=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise sophon.SophonError("simulated chunk failure")
        return real_fetch(pool, pkg, chunk, cancel)

    monkeypatch.setattr(sophon, "_fetch_chunk", flaky_fetch)
    with pytest.raises(dd.DirectError, match="simulated chunk failure"):
        dd.sync(plan_for(build), tmp_path, workers=1)

    assert (tmp_path / "f.bin").read_bytes() == old
    assert not (tmp_path / "f.bin.nadare-new").exists()
    assert not (tmp_path / ".nadare" / "sophon-game.done").exists()


def test_cancelled_update_keeps_old_file_and_cleans_staging_file(servers, tmp_path, monkeypatch):
    old = b"old" * 100
    (tmp_path / "f.bin").write_bytes(old)
    build = Build({"f.bin": b"new" * 100}, chunk_size=100)
    servers(build)
    cancel = Cancel()
    real_fetch = sophon._fetch_chunk
    calls = 0

    def cancel_after_first(pool, pkg, chunk, combined=None):
        nonlocal calls
        calls += 1
        data = real_fetch(pool, pkg, chunk, combined)
        if calls == 2:
            cancel.cancel()
        return data

    monkeypatch.setattr(sophon, "_fetch_chunk", cancel_after_first)
    with pytest.raises(Cancelled):
        dd.sync(plan_for(build), tmp_path, cancel=cancel, workers=1)

    assert (tmp_path / "f.bin").read_bytes() == old
    assert not (tmp_path / "f.bin.nadare-new").exists()
    assert not (tmp_path / ".nadare" / "sophon-game.done").exists()


def test_successful_update_atomically_replaces_file(servers, tmp_path):
    old = b"old" * 100
    new = b"new" * 100
    target = tmp_path / "f.bin"
    target.write_bytes(old)
    before = target.stat().st_ino
    build = Build({"f.bin": new}, chunk_size=100)
    servers(build)

    dd.sync(plan_for(build), tmp_path, workers=1)

    assert target.read_bytes() == new
    assert target.stat().st_ino != before
    assert not (tmp_path / "f.bin.nadare-new").exists()


def test_failed_then_successful_update_preserves_executable_mode(servers, tmp_path, monkeypatch):
    target = tmp_path / "game.bin"
    old = b"old" * 100
    new = b"new" * 100
    target.write_bytes(old)
    target.chmod(0o755)
    build = Build({"game.bin": new}, chunk_size=100)
    servers(build)
    real_fetch = sophon._fetch_chunk

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(sophon, "_fetch_chunk", real_fetch)
        raise sophon.SophonError("simulated transient chunk failure")

    monkeypatch.setattr(sophon, "_fetch_chunk", fail_once)
    with pytest.raises(dd.DirectError, match="simulated transient chunk failure"):
        dd.sync(plan_for(build), tmp_path, workers=1)

    assert target.read_bytes() == old
    assert target.stat().st_mode & 0o777 == 0o755
    dd.sync(plan_for(build), tmp_path, workers=1)

    assert target.read_bytes() == new
    assert target.stat().st_mode & 0o777 == 0o755


def test_unchanged_sophon_file_is_not_rewritten(servers, tmp_path):
    build = Build({"f.bin": b"unchanged" * 100}, chunk_size=100)
    servers(build)
    pkg = build.package()
    sophon.sync_package(pkg, tmp_path, workers=1)
    target = tmp_path / "f.bin"
    before = target.stat()

    sophon.sync_package(pkg, tmp_path, workers=1)

    after = target.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_stale_sophon_staging_file_is_removed_on_next_sync(servers, tmp_path):
    build = Build({"f.bin": b"recovered" * 100}, chunk_size=100)
    servers(build)
    (tmp_path / "f.bin.nadare-new").write_bytes(b"partial from a crash")

    dd.sync(plan_for(build), tmp_path, workers=1)

    assert (tmp_path / "f.bin").read_bytes() == build.files["f.bin"]
    assert not (tmp_path / "f.bin.nadare-new").exists()


def test_cancelled_fresh_install_resumes_only_missing_chunks(servers, tmp_path, monkeypatch):
    build = Build({"f.bin": b"resume me" * 100}, chunk_size=100)
    servers(build)
    cancel = Cancel()
    real_emit = sophon.download_module._emit_progress

    def cancel_after_first_written_chunk(say, stage, done, total):
        real_emit(say, stage, done, total)
        if done >= 100:
            cancel.cancel()

    monkeypatch.setattr(sophon.download_module, "_emit_progress", cancel_after_first_written_chunk)
    with pytest.raises(Cancelled):
        dd.sync(plan_for(build), tmp_path, cancel=cancel, workers=1)
    first_requests = len(build.chunk_requests())
    assert first_requests == 1

    monkeypatch.setattr(sophon.download_module, "_emit_progress", real_emit)
    dd.sync(plan_for(build), tmp_path, workers=1)

    assert (tmp_path / "f.bin").read_bytes() == build.files["f.bin"]
    assert len(build.chunk_requests()) - first_requests == 8
    assert not (tmp_path / "f.bin.nadare-new").exists()


def test_changed_file_is_replaced_before_next_file_download(servers, tmp_path, monkeypatch):
    old = {"a.bin": b"A" * 100, "b.bin": b"B" * 100}
    new = {"a.bin": b"a" * 100, "b.bin": b"b" * 100}
    for name, data in old.items():
        (tmp_path / name).write_bytes(data)
    build = Build(new, chunk_size=100)
    servers(build)
    b_chunks = {
        c.name
        for entry in sophon.parse_manifest(build.manifest_raw)
        if entry.path == "b.bin"
        for c in entry.chunks
    }
    real_fetch = sophon._fetch_chunk
    checked = []

    def observe_order(pool, pkg, chunk, cancel=None):
        if chunk.name in b_chunks:
            checked.append((tmp_path / "a.bin").read_bytes())
        return real_fetch(pool, pkg, chunk, cancel)

    monkeypatch.setattr(sophon, "_fetch_chunk", observe_order)
    dd.sync(plan_for(build), tmp_path, workers=1)

    assert checked == [new["a.bin"]]


def test_update_checks_space_before_staging_file(servers, tmp_path, monkeypatch):
    from nadare.core import diskspace

    old = b"old" * 100
    (tmp_path / "f.bin").write_bytes(old)
    build = Build({"f.bin": b"new" * 100}, chunk_size=100)
    servers(build)
    checked = []

    def no_space(path, needed, margin=0.05):
        checked.append((Path(path), needed))
        raise BackendError("simulated disk full", code=4)

    monkeypatch.setattr(diskspace, "check_space", no_space)
    with pytest.raises(BackendError, match="simulated disk full"):
        dd.sync(plan_for(build), tmp_path, workers=1)

    assert checked == [(tmp_path, len(build.files["f.bin"]))]
    assert (tmp_path / "f.bin").read_bytes() == old
    assert not (tmp_path / "f.bin.nadare-new").exists()


def test_existing_file_chunk_checks_run_in_workers_once_per_chunk(servers, tmp_path, monkeypatch):
    build = Build({"f.bin": b"unchanged" * 100}, chunk_size=100)
    servers(build)
    target = tmp_path / "f.bin"
    target.write_bytes(build.files["f.bin"])
    seen = []
    real_matches = sophon._chunk_matches

    def record_thread(fh, chunk):
        seen.append(threading.current_thread().name)
        return real_matches(fh, chunk)

    import threading

    monkeypatch.setattr(sophon, "_chunk_matches", record_thread)
    sophon.sync_package(build.package(), tmp_path, workers=2)

    chunk_count = len(sophon.parse_manifest(build.manifest_raw)[0].chunks)
    assert len(seen) == chunk_count
    assert all(name != "MainThread" for name in seen)


def test_shrinking_file_is_truncated(servers, tmp_path):
    (tmp_path / "f.bin").write_bytes(b"z" * 1000)
    build = Build({"f.bin": b"z" * 100}, chunk_size=100)
    servers(build)
    dd.sync(plan_for(build), tmp_path)
    assert (tmp_path / "f.bin").read_bytes() == b"z" * 100


def test_a_corrupt_chunk_from_the_server_fails_the_install(servers, tmp_path):
    build = Build({"f.bin": b"q" * 150}, chunk_size=100)
    name = next(k for k in build.objects if k.startswith("/chunks/"))
    build.objects[name] = zstandard.ZstdCompressor().compress(b"WRONG" * 20)  # not the declared md5
    servers(build)
    with pytest.raises(dd.DirectError):
        dd.sync(plan_for(build), tmp_path, workers=1)
    assert not (tmp_path / ".nadare" / "sophon-game.done").exists()


def test_cancel_stops_without_marking_done(servers, tmp_path):
    build = Build({"f.bin": b"c" * 1000}, chunk_size=100)
    servers(build)
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        dd.sync(plan_for(build), tmp_path, cancel=cancel)
    assert not (tmp_path / ".nadare" / "sophon-game.done").exists()


def test_cancel_with_queued_files_says_cancelled_not_an_error(servers, tmp_path, monkeypatch):
    """Cancelling a big install cancels the queued file tasks; that is a cancel, not a failure.

    Genshin's Cancel button ended in ``error: CancelledError`` because the cancelled futures
    raise ``concurrent.futures.CancelledError``, which is not ``Cancelled``.
    """
    build = Build({f"f{i}.bin": bytes([i % 250]) * 300 for i in range(400)}, chunk_size=100)
    servers(build)
    cancel = Cancel()
    real = sophon._fetch_chunk

    def fetch(*args, **kwargs):
        cancel.cancel()
        return real(*args, **kwargs)

    monkeypatch.setattr(sophon, "_fetch_chunk", fetch)
    with pytest.raises(Cancelled):
        dd.sync(plan_for(build), tmp_path, cancel=cancel, workers=1)
    assert not (tmp_path / ".nadare" / "sophon-game.done").exists()


def test_plan_missing_uses_the_done_marker(servers, tmp_path):
    build = Build({"f.bin": b"m" * 120}, chunk_size=100)
    servers(build)
    plan = plan_for(build)
    assert dd.plan_missing(plan, tmp_path) == ([], [])  # sophon packages are not archives/files...
    assert dd.sophon_missing(plan, tmp_path) == [plan.sophon[0]]
    dd.sync(plan, tmp_path)
    assert dd.sophon_missing(plan, tmp_path) == []
    other = dd.Plan("T", "2", sophon=(build.package(),))
    object.__setattr__(other.sophon[0], "manifest_id", "m2")
    assert dd.sophon_missing(other, tmp_path) == [
        other.sophon[0]
    ]  # a new build id is missing again


def test_unsafe_manifest_path_never_writes_outside(servers, tmp_path):
    build = Build({"ok.bin": b"1" * 10}, chunk_size=100)
    evil = field_bytes(
        1, field_bytes(1, "../x.bin") + field_varint(4, 0) + field_bytes(5, md5(b""))
    )
    build.objects["/manifests/m1"] = zstandard.ZstdCompressor().compress(evil)
    servers(build)
    with pytest.raises(dd.DirectError):
        dd.sync(plan_for(build), tmp_path / "game")
    assert not (tmp_path / "x.bin").exists()


def test_manifest_path_through_symlinked_parent_is_rejected(servers, tmp_path):
    build = Build({"link/save": b"attacker"}, chunk_size=100)
    servers(build)
    root = tmp_path / "game"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    original = outside / "save"
    original.write_bytes(b"USERDATA")
    (root / "link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(dd.DirectError, match="symlink|outside|unsafe"):
        dd.sync(plan_for(build), root)

    assert original.read_bytes() == b"USERDATA"
    assert not (root / ".nadare" / "sophon-game.done").exists()


def test_manifest_path_to_symlinked_file_is_rejected(servers, tmp_path):
    build = Build({"save": b"attacker"}, chunk_size=100)
    servers(build)
    root = tmp_path / "game"
    outside = tmp_path / "outside-save"
    root.mkdir()
    outside.write_bytes(b"USERDATA")
    (root / "save").symlink_to(outside)

    with pytest.raises(dd.DirectError, match="symlink|outside|unsafe"):
        dd.sync(plan_for(build), root)

    assert outside.read_bytes() == b"USERDATA"
    assert not (root / ".nadare" / "sophon-game.done").exists()


def test_update_refuses_symlinked_atomic_staging_target(servers, tmp_path):
    root = tmp_path / "game"
    root.mkdir()
    old = b"old" * 100
    (root / "f.bin").write_bytes(old)
    outside = tmp_path / "outside-stage"
    outside.write_bytes(b"USERDATA")
    (root / "f.bin.nadare-new").symlink_to(outside)
    build = Build({"f.bin": b"new" * 100}, chunk_size=100)
    servers(build)

    with pytest.raises(dd.DirectError, match="symlink|outside|unsafe"):
        dd.sync(plan_for(build), root, workers=1)

    assert (root / "f.bin").read_bytes() == old
    assert outside.read_bytes() == b"USERDATA"
    assert not (root / ".nadare" / "sophon-game.done").exists()


def test_symlinked_install_root_is_allowed(servers, tmp_path):
    build = Build({"save": b"regular content"}, chunk_size=100)
    servers(build)
    real_root = tmp_path / "real-game"
    real_root.mkdir()
    root_link = tmp_path / "game-link"
    root_link.symlink_to(real_root, target_is_directory=True)

    dd.sync(plan_for(build), root_link)

    assert (real_root / "save").read_bytes() == b"regular content"


# --------------------------------------------------------------- the HoYo source
BRANCHES = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
    "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=4ziysqXOQ8"
)
BUILD = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
    "?branch=main&package_id=PePf9OoV54&password=FakePass0003"
)


class FakeFetch:
    def __init__(self, routes: dict[str, bytes]):
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, url, headers=None):
        self.calls.append(url)
        if url not in self.routes:
            raise AssertionError(f"unexpected fetch: {url}")
        return self.routes[url]


def hsr_fetch() -> FakeFetch:
    return FakeFetch(
        {
            BRANCHES: (FIXTURES / "hoyo_getGameBranches_hsr.json").read_bytes(),
            BUILD: (FIXTURES / "hoyo_getBuild_hsr.json").read_bytes(),
        }
    )


def test_hoyo_sophon_titles_use_the_live_build_not_the_stale_package_list():
    f = hsr_fetch()
    plan = hoyo.resolve("hkrpg_global", f)
    assert plan.game_tag == "hsr" and plan.exe == "StarRail.exe" and plan.version == "4.6.0"
    assert not plan.archives and not plan.files
    game, audio = plan.sophon
    assert game.name == "hsr-4.6.0" and audio.name == "hsr-4.6.0-audio-en-us"
    assert game.manifest_url.startswith("https://autopatchos.starrails.com/client/sophon/manifests/")
    assert game.manifest_url.endswith(
        "/manifest_edb916e5a1ca140c_65fc23eec5dce74324cada65dc595341"
    )
    assert game.manifest_id == "manifest_edb916e5a1ca140c_65fc23eec5dce74324cada65dc595341"
    assert game.chunk_url.startswith("https://autopatchos.starrails.com/client/sophon/chunks/")
    assert game.size == 101062718244 and audio.size == 15109809977
    assert all("getGamePackages" not in u for u in f.calls)


def test_hoyo_sophon_language_choice_and_unknown_language():
    ja = hoyo.resolve("hkrpg_global", hsr_fetch(), language="ja-jp")
    assert ja.sophon[1].name.endswith("audio-ja-jp")
    with pytest.raises(dd.DirectError):
        hoyo.resolve("hkrpg_global", hsr_fetch(), language="xx-xx")


def test_hoyo_sophon_rejects_encrypted_builds():
    build = json.loads((FIXTURES / "hoyo_getBuild_hsr.json").read_bytes())
    build["data"]["manifests"][0]["chunk_download"]["encryption"] = 1
    f = FakeFetch(
        {
            BRANCHES: (FIXTURES / "hoyo_getGameBranches_hsr.json").read_bytes(),
            BUILD: json.dumps(build).encode(),
        }
    )
    with pytest.raises(dd.DirectError):
        hoyo.resolve("hkrpg_global", f)


@pytest.mark.parametrize(
    "biz,tag,exe,version,game_id,package_id,password",
    [
        (
            "hk4e_global",
            "genshin",
            "GenshinImpact.exe",
            "7.1.0",
            "gopR6Cufr3",
            "ScSYQBFhu9",
            "FakePass0002",
        ),
        (
            "nap_global",
            "zzz",
            "ZenlessZoneZero.exe",
            "3.3.0",
            "U5hbdsT9W7",
            "qsoIbfMm4x",
            "FakePass0005",
        ),
    ],
)
def test_hoyo_sophon_genshin_and_zzz_install_only_game_and_the_chosen_audio(
    biz, tag, exe, version, game_id, package_id, password
):
    branches = (
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
        f"?launcher_id=VYTpXlbWo8&game_ids%5B%5D={game_id}"
    )
    build = (
        "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
        f"?branch=main&package_id={package_id}&password={password}"
    )
    f = FakeFetch(
        {
            branches: (FIXTURES / f"hoyo_getGameBranches_{tag}.json").read_bytes(),
            build: (FIXTURES / f"hoyo_getBuild_{tag}.json").read_bytes(),
        }
    )
    # Content packs (ZZZ, #2197) have their own tests.
    plan = hoyo.resolve(biz, f, content_packs=False)
    assert plan.game_tag == tag and plan.exe == exe and plan.version == version
    game, audio = (
        plan.sophon
    )  # ZZZ's numeric on-demand resource packs and "mini-*" audio are skipped
    assert game.name == f"{tag}-{version}" and audio.name == f"{tag}-{version}-audio-en-us"
    assert game.size > 10**10 and audio.size > 10**8


def test_hoyo_honkai_impact_uses_its_sophon_game_and_asset_manifests():
    branches = (
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
        "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=5TIVvvcwtM"
    )
    build = (
        "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
        "?branch=main&package_id=19XDCbNucU&password=FakePass0001"
    )
    f = FakeFetch(
        {
            branches: (FIXTURES / "hoyo_getGameBranches_hi3.json").read_bytes(),
            build: (FIXTURES / "hoyo_getBuild_hi3.json").read_bytes(),
        }
    )
    plan = hoyo.resolve("bh3_global", f)
    assert plan.game_tag == "hi3" and plan.version == "9.1.0" and not plan.archives
    assert [p.name for p in plan.sophon] == ["hi3-9.1.0", "hi3-9.1.0-asb"]


def test_hoyo_split_audio_categories_are_all_part_of_the_chosen_language():
    """ZZZ 3.4.0 splits one language's voice into a base pack plus per-category packs.

    The publisher's 3.3.0 reply put all 79 voice files in the one ``en-us`` manifest; the
    3.4.0 reply keeps 21 shared files there and moves the chapter voice to ``en-us-10100``,
    ``en-us-10101``, ... Reading only the exact language would leave the story voice out and
    the update would prune the files the old version had.
    """
    branches = json.loads((FIXTURES / "hoyo_getGameBranches_zzz.json").read_bytes())
    branches["data"]["game_branches"][0]["main"].update(
        tag="3.4.0", package_id="SplitPkg0001", password="SplitPass0001"
    )
    branches_url = (
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
        "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=U5hbdsT9W7"
    )
    build_url = (
        "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
        "?branch=main&package_id=SplitPkg0001&password=SplitPass0001"
    )

    def entry(field: str, size: int) -> dict:
        return {
            "category_id": "1",
            "category_name": field,
            "matching_field": field,
            "manifest": {
                "id": f"manifest_{field}",
                "checksum": "",
                "compressed_size": "10",
                "uncompressed_size": "20",
            },
            "manifest_download": {
                "encryption": 0,
                "password": "",
                "compression": 1,
                "url_prefix": "https://cdn.invalid/manifests",
                "url_suffix": "",
            },
            "chunk_download": {
                "encryption": 0,
                "password": "",
                "compression": 1,
                "url_prefix": "https://cdn.invalid/chunks",
                "url_suffix": "",
            },
            "stats": {
                "compressed_size": str(size),
                "uncompressed_size": str(size),
                "file_count": "1",
                "chunk_count": "1",
            },
        }

    reply = {
        "retcode": 0,
        "message": "OK",
        "data": {
            "build_id": "SplitBuild",
            "tag": "3.4.0",
            "manifests": [
                entry("game", 100),
                entry("en-us", 200),
                entry("en-us-10100", 300),
                entry("en-us-10101", 400),
                entry("ja-jp", 500),
                entry("mini-en-us", 600),
                entry("10108", 700),
            ],
        },
    }
    f = FakeFetch(
        {
            branches_url: json.dumps(branches).encode(),
            build_url: json.dumps(reply).encode(),
        }
    )
    plan = hoyo.resolve("nap_global", f, content_packs=False)

    # The base language pack still comes last, so the packs that follow it in a later version
    # are on disk (and in a ledger) before the base package decides what to prune.
    assert [p.name for p in plan.sophon] == [
        "zzz-3.4.0",
        "zzz-3.4.0-audio-en-us-10100",
        "zzz-3.4.0-audio-en-us-10101",
        "zzz-3.4.0-audio-en-us",
    ]
    # Other languages, the on-demand resource categories and the old duplicate "mini-*"
    # audio stay out, exactly as before.
    assert not any(
        "ja-jp" in p.name or "mini" in p.name or p.name.endswith("-10108")
        for p in plan.sophon
    )

    base = plan.sophon[-1]
    part = plan.sophon[1]
    # Each receipt drops only its own earlier version: a part must never claim the old
    # single-language receipt, whose files it does not list.
    assert re.fullmatch(base.supersedes, "zzz-3.3.0-audio-en-us")
    assert not re.fullmatch(base.supersedes, "zzz-3.3.0-audio-en-us-10100")
    assert re.fullmatch(part.supersedes, "zzz-3.3.0-audio-en-us-10100")
    assert not re.fullmatch(part.supersedes, "zzz-3.3.0-audio-en-us")


AUDIO_DIR = "ZenlessZoneZero_Data/StreamingAssets/Audio/Windows/Full/En"


def test_zzz_split_audio_update_keeps_the_chapter_voice_it_had(servers, tmp_path):
    """A 3.3.0 receipt owned the base and the chapter voice; the split update keeps both."""
    common = AUDIO_DIR + "/External_En_0.pck"
    chapter = AUDIO_DIR + "/10100.pck"
    old_chapter = b"P" * 300
    new_chapter = old_chapter[:200] + b"N" * 100  # one chunk changed, two unchanged
    base_build = Build({common: b"C" * 300}, chunk_size=100)
    part_build = Build({chapter: new_chapter}, chunk_size=100)
    servers(base_build)
    servers(part_build)
    (tmp_path / common).parent.mkdir(parents=True)
    (tmp_path / common).write_bytes(b"C" * 300)
    (tmp_path / chapter).write_bytes(old_chapter)
    state = tmp_path / ".nadare"
    state.mkdir()
    (state / "sophon-zzz-3.3.0-audio-en-us.files").write_text(f"{common}\n{chapter}\n")
    (state / "sophon-zzz-3.3.0-audio-en-us.done").write_text("old-manifest")
    plan = dd.Plan(
        "zzz",
        "3.4.0",
        sophon=(
            replace(
                part_build.package("zzz-3.4.0-audio-en-us-10100"),
                supersedes=r"zzz-[^-/]+-audio-en-us-10100",
            ),
            replace(
                base_build.package("zzz-3.4.0-audio-en-us"),
                supersedes=r"zzz-[^-/]+-audio-en-us",
            ),
        ),
    )

    dd.sync(plan, tmp_path, workers=1)

    assert (tmp_path / chapter).read_bytes() == new_chapter
    assert (tmp_path / common).read_bytes() == b"C" * 300
    # The unchanged chunks came from the voice file already on disk, and the base package
    # did not delete the chapter file before the part package refreshed it.
    assert len(part_build.chunk_requests()) == 1
    assert len(base_build.chunk_requests()) == 0
    assert not (state / "sophon-zzz-3.3.0-audio-en-us.files").exists()
    assert (state / "sophon-zzz-3.4.0-audio-en-us.files").exists()
    assert (state / "sophon-zzz-3.4.0-audio-en-us-10100.files").exists()


def test_a_flaky_cdn_is_retried(servers, tmp_path, monkeypatch):
    monkeypatch.setattr(sophon.time, "sleep", lambda s: None)
    build = Build({"f.bin": b"r" * 250}, chunk_size=100)
    s = servers(build)
    s.fail_next = 2  # the first two GETs (the manifest, then a chunk) answer 503
    dd.sync(plan_for(build), tmp_path, workers=1)
    assert (tmp_path / "f.bin").read_bytes() == b"r" * 250


# --------------------------------------------------------------- audit follow-ups
def test_verify_remote_reads_a_file_once_for_md5_and_crc32(tmp_path, monkeypatch):
    import zlib

    data = b"v" * 5000
    path = tmp_path / "f.bin"
    path.write_bytes(data)
    crc = f"{zlib.crc32(data) & 0xFFFFFFFF:08X}"
    rf = dd.RemoteFile("f.bin", "https://x/f", len(data), md5=md5(data), crc32=crc)

    def boom(*_args):
        raise AssertionError("a second read pass for crc32")

    monkeypatch.setattr(dd, "_crc32_file", boom)
    assert dd._verify_remote(path, rf) is True
    bad = dd.RemoteFile("f.bin", "https://x/f", len(data), md5=md5(data), crc32="00000000")
    assert dd._verify_remote(path, bad) is False
    bad_md5 = dd.RemoteFile("f.bin", "https://x/f", len(data), md5="0" * 32, crc32=crc)
    assert dd._verify_remote(path, bad_md5) is False


def test_a_fresh_install_does_not_hash_the_zero_filled_files(servers, tmp_path, monkeypatch):
    build = Build({"f.bin": b"n" * 450}, chunk_size=100)
    servers(build)
    calls = []
    real = sophon._chunk_matches
    monkeypatch.setattr(
        sophon, "_chunk_matches", lambda fh, chunk: calls.append(1) or real(fh, chunk)
    )
    dd.sync(plan_for(build), tmp_path)
    assert calls == []  # the file did not exist: every chunk is fetched without reading it back
    dd.sync(plan_for(build), tmp_path)
    assert len(calls) == 5  # a re-sync still verifies every chunk


def test_install_progress_is_throttled_but_ends_at_the_total(servers, tmp_path):
    build = Build({"f.bin": b"p" * 5000}, chunk_size=10)  # 500 chunks
    servers(build)
    events = []
    dd.sync(plan_for(build), tmp_path, emit=events.append, workers=1)
    progress = [e for e in events if e.kind == "progress"]
    assert 2 <= len(progress) < 120
    assert progress[-1].data["done"] == progress[-1].data["total"] == 5000


def test_sophon_plans_get_many_workers():
    pkg = sophon.SophonPackage("g", "https://x/m", "https://x/c", "m1", 1)
    assert dd.plan_workers(dd.Plan("T", "1", sophon=(pkg,))) >= 16
    assert dd.plan_workers(dd.Plan("T", "1")) == dd.default_workers(0)


def test_direct_backend_reports_an_unfinished_sophon_package_as_missing(tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends import direct

    pkg = sophon.SophonPackage("g-1", "https://x/m", "https://x/c", "m1", 1)
    plan = dd.Plan("T", "1", sophon=(pkg,))
    monkeypatch.setattr(
        direct.GenshinBackend, "plan_factory", staticmethod(lambda fetch=None: plan)
    )
    backend = direct.GenshinBackend(
        make_context(tmp_path, "direct-genshin", {"install_dir": str(tmp_path / "game")}, "g")
    )
    assert [e.path for e in backend._missing_entries(verify=False)] == ["g-1"]
    done = tmp_path / "game" / ".nadare"
    done.mkdir(parents=True)
    (done / "sophon-g-1.done").write_text("m1")
    assert backend._missing_entries(verify=False) == []


def test_a_missing_zstandard_does_not_break_importing_or_the_other_games(monkeypatch):
    import importlib
    import sys

    monkeypatch.setitem(sys.modules, "zstandard", None)  # `import zstandard` now raises
    for name in [n for n in sys.modules if n.startswith("nadare.backends.direct")] + [
        "nadare.core.sophon",
        "nadare.core.directdl",
    ]:  # the per-game modules too, or the cached ones skip their imports (#1601 split)
        monkeypatch.delitem(sys.modules, name, raising=False)
        parent, _, child = name.rpartition(".")
        if parent in sys.modules:  # `from . import x` reuses the package attribute
            monkeypatch.delattr(sys.modules[parent], child, raising=False)
    mod = importlib.import_module("nadare.core.sophon")  # must import without it
    importlib.import_module("nadare.backends.direct")
    assert "nadare.backends.direct_games" in sys.modules  # really re-imported without it
    with pytest.raises(mod.SophonError, match="zstandard"):
        mod._zstd()


def test_a_crash_after_the_marker_does_not_orphan_the_files_the_new_build_dropped(
    servers, tmp_path, monkeypatch
):
    """#612: the ledger keeps the old paths until the stale files are really gone."""
    old = Build({"keep.bin": b"k" * 100, "gone.bin": b"g" * 100}, chunk_size=100)
    servers(old)
    dd.sync(plan_for(old), tmp_path, workers=1)
    new = Build({"keep.bin": b"k" * 100}, chunk_size=100)
    servers(new)

    real_cleanup = sophon._cleanup_stale_files

    def killed(*_args, **_kwargs):
        raise KeyboardInterrupt  # stands in for a SIGKILL after the marker was written

    monkeypatch.setattr(sophon, "_cleanup_stale_files", killed)
    with pytest.raises(KeyboardInterrupt):
        dd.sync(plan_for(new), tmp_path, workers=1)
    assert (tmp_path / "gone.bin").exists()
    ledger = sophon._ledger_path(new.package(), tmp_path)
    assert "gone.bin" in ledger.read_text(encoding="utf-8")

    monkeypatch.setattr(sophon, "_cleanup_stale_files", real_cleanup)
    dd.sync(plan_for(new), tmp_path, workers=1)

    assert not (tmp_path / "gone.bin").exists()
    assert (tmp_path / "keep.bin").read_bytes() == b"k" * 100
    assert "gone.bin" not in ledger.read_text(encoding="utf-8")


def test_the_ledger_holds_only_the_current_files_after_a_clean_sync(servers, tmp_path):
    old = Build({"keep.bin": b"k" * 100, "gone.bin": b"g" * 100}, chunk_size=100)
    servers(old)
    dd.sync(plan_for(old), tmp_path, workers=1)
    new = Build({"keep.bin": b"k" * 100, "added.bin": b"a" * 100}, chunk_size=100)
    servers(new)
    dd.sync(plan_for(new), tmp_path, workers=1)
    ledger = sophon._ledger_path(new.package(), tmp_path)
    assert sorted(ledger.read_text(encoding="utf-8").split()) == ["added.bin", "keep.bin"]
    assert not (tmp_path / "gone.bin").exists()


def test_the_ledger_is_not_narrowed_when_the_prune_was_skipped(servers, tmp_path, monkeypatch):
    """#612: an unreadable sibling ledger makes ownership uncertain; keep the old paths."""
    old = Build({"keep.bin": b"k" * 100, "gone.bin": b"g" * 100}, chunk_size=100)
    servers(old)
    dd.sync(plan_for(old), tmp_path, workers=1)
    new = Build({"keep.bin": b"k" * 100}, chunk_size=100)
    servers(new)
    real = sophon._other_package_paths
    monkeypatch.setattr(sophon, "_other_package_paths", lambda *_a, **_k: None)
    dd.sync(plan_for(new), tmp_path, workers=1)
    ledger = sophon._ledger_path(new.package(), tmp_path)
    assert (tmp_path / "gone.bin").exists()
    assert "gone.bin" in ledger.read_text(encoding="utf-8")

    monkeypatch.setattr(sophon, "_other_package_paths", real)
    dd.sync(plan_for(new), tmp_path, workers=1)
    assert not (tmp_path / "gone.bin").exists()
    assert "gone.bin" not in ledger.read_text(encoding="utf-8")


def test_the_cleanup_reports_whether_it_finished(tmp_path):
    (tmp_path / "a.bin").write_bytes(b"x")
    ledger = tmp_path / ".nadare" / "sophon-T.files"
    assert sophon._cleanup_stale_files(tmp_path, ["a.bin"], [], ledger) is True
    assert not (tmp_path / "a.bin").exists()


def test_a_file_that_cannot_be_removed_keeps_the_old_paths(servers, tmp_path, monkeypatch):
    old = Build({"keep.bin": b"k" * 100, "gone.bin": b"g" * 100}, chunk_size=100)
    servers(old)
    dd.sync(plan_for(old), tmp_path, workers=1)
    new = Build({"keep.bin": b"k" * 100}, chunk_size=100)
    servers(new)
    real_unlink = sophon.Path.unlink

    def stubborn(self, *args, **kwargs):
        if self.name == "gone.bin":
            raise PermissionError("busy")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(sophon.Path, "unlink", stubborn)
    dd.sync(plan_for(new), tmp_path, workers=1)
    ledger = sophon._ledger_path(new.package(), tmp_path)
    assert "gone.bin" in ledger.read_text(encoding="utf-8")
    monkeypatch.setattr(sophon.Path, "unlink", real_unlink)
    dd.sync(plan_for(new), tmp_path, workers=1)
    assert not (tmp_path / "gone.bin").exists()


@pytest.mark.parametrize("status", [404, 429])
def test_chunk_retry_policy(monkeypatch, status):
    from contextlib import nullcontext
    from types import SimpleNamespace

    cancel = Cancel()
    attempts = []
    waits = []

    def request(url, **kwargs):
        attempts.append(kwargs.get("cancel"))
        headers = {"Retry-After": "3"} if status == 429 else {}
        return nullcontext(SimpleNamespace(status=status, headers=headers))

    def stop(seconds):
        waits.append(seconds)
        cancel.cancel()

    monkeypatch.setattr(sophon.time, "sleep", stop)
    monkeypatch.setattr(sophon.download_module, "wait", lambda seconds, _: stop(seconds))
    pool = SimpleNamespace(open=request)
    with pytest.raises(Cancelled if status == 429 else sophon.SophonError):
        sophon._fetch_bytes(pool, "https://cdn.example/chunk", 100, cancel)
    assert attempts == [cancel]
    assert waits == ([3] if status == 429 else [])
