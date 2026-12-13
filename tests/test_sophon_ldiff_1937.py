# SPDX-License-Identifier: GPL-3.0-or-later
"""Sophon updates from the publisher's per-file diffs (getPatchBuild + ldiff, #1937).

Genshin, Star Rail and ZZZ publish, next to the chunk build, a patch build: a manifest that
says, per new file, which slice of a shared diff file (an "ldiff") turns the installed copy
into the new one. Applied with the HDiffPatch reader of #1958, an update downloads the diffs
instead of every changed chunk. Any file the diff cannot produce (with its md5) is left to the
chunk path, and with no patch build the update runs exactly as before.

The diffs here are the reference ``HDIFF13`` patches of ``tests/data/hdiffpatch``; the builds
are fake and served from localhost.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from test_sophon import (  # noqa: F401 - fixture reuse
    BRANCHES,
    Build,
    field_bytes,
    field_varint,
    hsr_fetch,
    md5,
    servers,
    zstandard,
)

from nadare.core import diskspace, download, sophon, transfer
from nadare.core.backends import BackendError
from nadare.core.sources import hoyo

FIX = Path(__file__).parent / "data" / "hdiffpatch"
_spec = importlib.util.spec_from_file_location("hpatch_inputs_1937", FIX / "inputs.py")
assert _spec is not None and _spec.loader is not None
_inputs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_inputs)
DATA = _inputs.inputs()
OLD, NEW = DATA["old.bin"], DATA["new.bin"]
S_OLD, S_NEW = DATA["small-old.bin"], DATA["small-new.bin"]
P_BIG = (FIX / "p-zstd.hdiff").read_bytes()  # old.bin -> new.bin
P_SMALL = (FIX / "p-small.hdiff").read_bytes()  # small-old.bin -> small-new.bin
P_EMPTY = (FIX / "p-from-empty.hdiff").read_bytes()  # nothing -> new.bin
RAW = b"a plain new file, copied out of the diff blob. " * 7
KEEP = b"unchanged file " * 9
GAME_OLD = r"gi-[^-/]+"


def _chunks(data: bytes) -> int:
    return math.ceil(len(data) / 100)


def _install_old(servers, root, files):  # noqa: F811
    old = Build(files)
    servers(old)
    pkg = dataclasses.replace(old.package("gi-1.0.0"), supersedes=GAME_OLD)
    sophon.sync_package(pkg, root)
    return old


def _patch_build(
    build, items, *, mode=1, tag="1.0.0", blob_md5=None, blob_id="8986170f4b11aa26_1ef5"
):
    """Put one ldiff blob and a patch manifest for ``items`` on ``build``'s server.

    ``items`` are ``(path, new bytes, slice bytes, old name, old bytes)``; an empty old name is a
    new file.
    """
    blob = b"".join(item[2] for item in items)
    entries = b""
    offset = 0
    for path, new, payload, orig_name, orig in items:
        piece = (
            field_bytes(1, blob_id)
            + field_bytes(2, "1.1.0")
            + field_bytes(3, "build")
            + field_varint(4, len(blob))
            + field_bytes(5, blob_md5 or md5(blob))
            + field_varint(6, offset)
            + field_varint(7, len(payload))
        )
        if orig_name:
            piece += (
                field_bytes(8, orig_name) + field_varint(9, len(orig)) + field_bytes(10, md5(orig))
            )
        offset += len(payload)
        entries += field_bytes(
            1,
            field_bytes(1, path)
            + field_varint(2, len(new))
            + field_bytes(3, md5(new))
            + field_bytes(4, field_bytes(1, tag) + field_bytes(2, piece)),
        )
    raw = entries + field_varint(3, mode)
    build.objects["/patch/pm"] = zstandard.ZstdCompressor().compress(raw)
    build.objects["/diffs/" + blob_id] = blob
    return sophon.PatchSource(
        tag=tag,
        manifest_url=build.server.url + "/patch/pm",
        manifest_md5=md5(raw),
        diff_url=build.server.url + "/diffs",
    )


def _lookup(source):
    calls: list[str] = []

    def patch(name):
        calls.append(name)
        return source if name == "gi-1.0.0" else None

    patch.calls = calls  # type: ignore[attr-defined]
    return patch


def _update(servers, root, files, items, **kw):  # noqa: F811
    new = Build(files)
    servers(new)
    source = _patch_build(new, items, **kw) if items is not None else None
    lookup = _lookup(source)
    pkg = dataclasses.replace(new.package("gi-1.1.0"), supersedes=GAME_OLD, patch=lookup)
    sophon.sync_package(pkg, root)
    return new, lookup


def _leftovers(root: Path) -> list[str]:
    found = [
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.name.endswith((".nadare-new", ".part")) or ".nadare-new." in p.name
    ]
    ldiff = root / sophon.STATE_DIR / "ldiff"
    if ldiff.exists():
        found += [p.relative_to(root).as_posix() for p in ldiff.rglob("*")] or ["ldiff/"]
    return found


def _blob_requests(build):
    return [r for r in build.server.requests if "/diffs/" in r]


# ------------------------------------------------------------------ patched files
def test_a_changed_file_is_built_from_its_diff_not_downloaded(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"a.bin": OLD, "keep.bin": KEEP})
    new, lookup = _update(
        servers,
        tmp_path,
        {"a.bin": NEW, "keep.bin": KEEP},
        [("a.bin", NEW, P_BIG, "a.bin", OLD)],
    )
    assert lookup.calls == ["gi-1.0.0"]
    assert (tmp_path / "a.bin").read_bytes() == NEW
    assert (tmp_path / "keep.bin").read_bytes() == KEEP
    assert new.chunk_requests() == []
    assert len(_blob_requests(new)) == 1
    assert _leftovers(tmp_path) == []


def test_a_renamed_file_is_patched_from_its_old_name(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"s.bin": S_OLD})
    new, _ = _update(
        servers, tmp_path, {"t.bin": S_NEW}, [("t.bin", S_NEW, P_SMALL, "s.bin", S_OLD)]
    )
    assert (tmp_path / "t.bin").read_bytes() == S_NEW
    assert new.chunk_requests() == []
    assert not (tmp_path / "s.bin").exists()  # the old name is still pruned


def test_a_new_file_is_copied_out_of_the_blob(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"keep.bin": KEEP})
    new, _ = _update(
        servers,
        tmp_path,
        {"keep.bin": KEEP, "fresh.bin": RAW},
        [("fresh.bin", RAW, RAW, "", None)],
        mode=1,
    )
    assert (tmp_path / "fresh.bin").read_bytes() == RAW
    assert new.chunk_requests() == []


def test_in_patch_mode_2_a_new_file_is_a_diff_from_nothing(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"keep.bin": KEEP})
    new, _ = _update(
        servers,
        tmp_path,
        {"keep.bin": KEEP, "new.bin": NEW},
        [("new.bin", NEW, P_EMPTY, "", None)],
        mode=2,
    )
    assert (tmp_path / "new.bin").read_bytes() == NEW
    assert new.chunk_requests() == []


def test_an_old_file_that_is_also_a_target_is_read_before_it_is_replaced(
    servers,  # noqa: F811
    tmp_path,
):
    # a.bin is rewritten from s.bin, and its old bytes are the source of b.bin. The manifest
    # lists a.bin first, so replacing it at once would break b.bin's diff.
    _install_old(servers, tmp_path, {"a.bin": OLD, "s.bin": S_OLD})
    new, _ = _update(
        servers,
        tmp_path,
        {"a.bin": S_NEW, "b.bin": NEW},
        [("a.bin", S_NEW, P_SMALL, "s.bin", S_OLD), ("b.bin", NEW, P_BIG, "a.bin", OLD)],
    )
    assert (tmp_path / "a.bin").read_bytes() == S_NEW
    assert (tmp_path / "b.bin").read_bytes() == NEW
    assert new.chunk_requests() == []
    assert not (tmp_path / "s.bin").exists()
    assert _leftovers(tmp_path) == []


# ------------------------------------------------------------------ per-file fallback
def test_a_diff_that_fails_falls_back_to_chunks(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"a.bin": OLD, "s.bin": S_OLD})
    broken = P_SMALL[:-1] + bytes([P_SMALL[-1] ^ 0xFF])
    new, _ = _update(
        servers,
        tmp_path,
        {"a.bin": NEW, "s.bin": S_NEW},
        [("a.bin", NEW, P_BIG, "a.bin", OLD), ("s.bin", S_NEW, broken, "s.bin", S_OLD)],
    )
    assert (tmp_path / "a.bin").read_bytes() == NEW
    assert (tmp_path / "s.bin").read_bytes() == S_NEW
    assert len(new.chunk_requests()) == _chunks(S_NEW)  # only the file the diff failed
    assert _leftovers(tmp_path) == []


def test_a_blob_with_the_wrong_md5_is_not_used(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"s.bin": S_OLD})
    new, _ = _update(
        servers,
        tmp_path,
        {"s.bin": S_NEW},
        [("s.bin", S_NEW, P_SMALL, "s.bin", S_OLD)],
        blob_md5="0" * 32,
    )
    assert (tmp_path / "s.bin").read_bytes() == S_NEW
    assert len(new.chunk_requests()) == _chunks(S_NEW)
    assert _leftovers(tmp_path) == []


def test_an_old_file_that_is_now_a_link_is_not_patched(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"s.bin": S_OLD})
    outside = tmp_path.parent / f"{tmp_path.name}-outside.bin"
    outside.write_bytes(S_OLD)
    (tmp_path / "s.bin").unlink()
    (tmp_path / "s.bin").symlink_to(outside)
    new, _ = _update(
        servers, tmp_path, {"t.bin": S_NEW}, [("t.bin", S_NEW, P_SMALL, "s.bin", S_OLD)]
    )
    assert (tmp_path / "t.bin").read_bytes() == S_NEW
    assert len(new.chunk_requests()) == _chunks(S_NEW)
    assert outside.read_bytes() == S_OLD


# ------------------------------------------------------------------ whole fallback
def test_without_a_diff_for_the_installed_version_the_update_runs_as_before(
    servers,  # noqa: F811
    tmp_path,
):
    _install_old(servers, tmp_path, {"a.bin": OLD})
    new, lookup = _update(servers, tmp_path, {"a.bin": NEW}, None)
    assert lookup.calls == ["gi-1.0.0"]
    assert (tmp_path / "a.bin").read_bytes() == NEW
    assert len(new.chunk_requests()) == _chunks(NEW)


def test_diffs_for_another_version_are_not_used(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"a.bin": OLD})
    new = Build({"a.bin": NEW})
    servers(new)
    source = _patch_build(new, [("a.bin", NEW, P_BIG, "a.bin", OLD)], tag="0.9.0")
    source = dataclasses.replace(source, tag="1.0.0")  # the manifest only has 0.9.0 diffs
    pkg = dataclasses.replace(
        new.package("gi-1.1.0"), supersedes=GAME_OLD, patch=lambda name: source
    )
    sophon.sync_package(pkg, tmp_path)
    assert (tmp_path / "a.bin").read_bytes() == NEW
    assert len(new.chunk_requests()) == _chunks(NEW)
    assert _blob_requests(new) == []


def test_a_patch_lookup_that_raises_never_fails_the_update(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"a.bin": OLD})
    new = Build({"a.bin": NEW})
    servers(new)

    def patch(name):
        raise RuntimeError("getPatchBuild said no")

    pkg = dataclasses.replace(new.package("gi-1.1.0"), supersedes=GAME_OLD, patch=patch)
    sophon.sync_package(pkg, tmp_path)
    assert (tmp_path / "a.bin").read_bytes() == NEW
    assert len(new.chunk_requests()) == _chunks(NEW)


def test_a_missing_patch_manifest_updates_as_before(servers, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sophon.time, "sleep", lambda seconds: None)  # skip the retry backoff
    _install_old(servers, tmp_path, {"a.bin": OLD})
    new = Build({"a.bin": NEW})
    servers(new)
    source = _patch_build(new, [("a.bin", NEW, P_BIG, "a.bin", OLD)])
    del new.objects["/patch/pm"]
    pkg = dataclasses.replace(
        new.package("gi-1.1.0"), supersedes=GAME_OLD, patch=lambda name: source
    )
    sophon.sync_package(pkg, tmp_path)
    assert (tmp_path / "a.bin").read_bytes() == NEW
    assert len(new.chunk_requests()) == _chunks(NEW)


def test_without_an_earlier_ledger_no_patch_build_is_asked_for(servers, tmp_path):  # noqa: F811
    new, lookup = _update(servers, tmp_path, {"a.bin": NEW}, [])
    assert lookup.calls == []
    assert (tmp_path / "a.bin").read_bytes() == NEW


def test_space_for_the_diffs_and_the_staged_files_is_checked_first(
    servers,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    _install_old(servers, tmp_path, {"a.bin": OLD})
    asked: list[int] = []
    real = diskspace.check_space

    def check_space(path, amount, *args, **kwargs):
        if sophon.STATE_DIR in Path(path).parts:
            asked.append(amount)
            raise BackendError("not enough space for the diffs")
        return real(path, amount, *args, **kwargs)

    monkeypatch.setattr(diskspace, "check_space", check_space)
    new, _ = _update(servers, tmp_path, {"a.bin": NEW}, [("a.bin", NEW, P_BIG, "a.bin", OLD)])
    assert asked and asked[0] >= len(P_BIG) + len(NEW)
    assert _blob_requests(new) == []  # nothing was fetched for the diffs
    assert (tmp_path / "a.bin").read_bytes() == NEW  # the chunk path still did the update
    assert _leftovers(tmp_path) == []


# ------------------------------------------------------------------ hoyo
PATCH_URL = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getPatchBuild"
    "?branch=main&package_id=PePf9OoV54&password=FakePass0003"
)


def _patch_reply(fields=("game", "en-us")) -> bytes:
    manifests = [
        {
            "matching_field": field,
            "manifest": {"id": f"pm_{field}", "checksum": "ab" * 16},
            "manifest_download": {
                "url_prefix": "https://cdn.example/manifests",
                "url_suffix": "",
                "compression": 1,
                "encryption": 0,
            },
            "diff_download": {
                "url_prefix": "https://cdn.example/diffs/",
                "url_suffix": "",
                "compression": 0,
                "encryption": 0,
            },
            "stats": {"4.5.0": {"compressed_size": "10", "uncompressed_size": "20"}},
        }
        for field in fields
    ]
    return json.dumps({"retcode": 0, "message": "OK", "data": {"manifests": manifests}}).encode()


class FakePost:
    def __init__(self, reply: bytes):
        self.reply = reply
        self.calls: list[str] = []

    def __call__(self, url):
        self.calls.append(url)
        return self.reply


def test_hoyo_packages_find_their_patch_build_for_a_diff_tag():
    post = FakePost(_patch_reply())
    game, audio = hoyo.resolve("hkrpg_global", hsr_fetch(), post=post).sophon
    assert post.calls == []  # nothing is asked until a sync wants it
    source = game.patch("hsr-4.5.0")
    assert source == sophon.PatchSource(
        tag="4.5.0",
        manifest_url="https://cdn.example/manifests/pm_game",
        manifest_md5="ab" * 16,
        diff_url="https://cdn.example/diffs",
        download_bytes=10,  # stats["4.5.0"].compressed_size (#1937 update size)
    )
    assert audio.patch("hsr-4.5.0-audio-en-us").manifest_url.endswith("/pm_en-us")
    assert post.calls == [PATCH_URL]  # one getPatchBuild serves every package


def test_hoyo_asks_for_no_patch_build_for_a_tag_outside_diff_tags():
    post = FakePost(_patch_reply())
    game, audio = hoyo.resolve("hkrpg_global", hsr_fetch(), post=post).sophon
    assert game.patch("hsr-4.4.0") is None  # diff_tags is ["4.5.0"]
    assert game.patch("hsr-4.6.0") is None  # the current version
    assert game.patch("hsr-4.5.0-audio-en-us") is None  # another package's name
    assert audio.patch("hsr-4.5.0") is None
    assert game.patch("hsr-../x") is None
    assert post.calls == []
    assert BRANCHES.endswith("4ziysqXOQ8")


def test_hoyo_patch_lookup_without_the_package_in_the_reply_is_none():
    post = FakePost(_patch_reply(fields=("en-us",)))
    game, _ = hoyo.resolve("hkrpg_global", hsr_fetch(), post=post).sophon
    assert game.patch("hsr-4.5.0") is None


def test_hoyo_patch_build_with_an_unsafe_url_or_encryption_is_refused():
    reply = json.loads(_patch_reply())
    reply["data"]["manifests"][0]["diff_download"]["url_prefix"] = "http://cdn.example/d"
    reply["data"]["manifests"][1]["manifest_download"]["encryption"] = 1
    post = FakePost(json.dumps(reply).encode())
    game, audio = hoyo.resolve("hkrpg_global", hsr_fetch(), post=post).sophon
    with pytest.raises(hoyo.directdl.DirectError):
        game.patch("hsr-4.5.0")
    with pytest.raises(hoyo.directdl.DirectError):
        audio.patch("hsr-4.5.0-audio-en-us")


def test_hoyo_with_a_test_fetch_and_no_post_never_reaches_the_network():
    game, audio = hoyo.resolve("hkrpg_global", hsr_fetch()).sophon
    assert game.patch is None and audio.patch is None


def test_hoyo_predownload_plans_get_no_patch_lookup():
    from test_hi3_sophon import BRANCHES_JSON, _fetch

    branches = json.loads(json.dumps(BRANCHES_JSON))
    branch = branches["data"]["game_branches"][0]
    branch["pre_download"] = {**branch["main"], "tag": "9.2.0", "branch": "predownload"}
    plan = hoyo.resolve_predownload("bh3_global", _fetch(branches=branches))
    assert plan is not None and all(pkg.patch is None for pkg in plan.sophon)


@pytest.fixture
def offline(monkeypatch):
    """Serve synthetic builds through the normal transfer meter without a socket."""
    builds = {}

    def serve(build):
        host = f"build{len(builds)}.invalid"
        builds[host] = build
        build.server = SimpleNamespace(url=f"https://{host}", requests=[])

    def fetch(pool, url, **kwargs):
        parts = urlsplit(url)
        build = builds[parts.netloc]
        build.server.requests.append(parts.path)
        data = build.objects[parts.path]
        offset = 0
        requested = (kwargs.get("headers") or {}).get("Range")
        if requested:
            offset = int(requested.removeprefix("bytes=").removesuffix("-"))

        class Body(io.BytesIO):
            status = 206 if offset else 200
            headers = {
                "Content-Length": str(len(data) - offset),
                "Content-Range": f"bytes {offset}-{len(data) - 1}/{len(data)}",
            }

        body = Body(data[offset:])
        return transfer.Response(body, url)

    monkeypatch.setattr(download.HttpClientPool, "open", fetch)
    monkeypatch.setattr(download, "_pool_can_serve", lambda url: True)
    return serve


def test_a_failed_patch_run_leaves_no_diff_folder(offline, tmp_path, monkeypatch):
    """An error while placing files must not leave the downloaded blobs behind (#2260)."""
    from nadare.core import sophon_ldiff

    _install_old(offline, tmp_path, {"a.bin": OLD})

    def broken(*a, **kw):
        raise OSError("disk went away")

    monkeypatch.setattr(sophon_ldiff, "_patch_all", broken)
    new, _ = _update(offline, tmp_path, {"a.bin": NEW}, [("a.bin", NEW, P_BIG, "a.bin", OLD)])
    assert new.chunk_requests()
    assert (tmp_path / "a.bin").read_bytes() == NEW
    assert not (tmp_path / sophon.STATE_DIR / "ldiff").exists()
