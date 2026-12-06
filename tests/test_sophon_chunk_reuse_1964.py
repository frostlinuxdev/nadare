# SPDX-License-Identifier: GPL-3.0-or-later
"""Sophon reuses chunks already on disk under another name or offset (#1964).

Reuse used to be tied to the same path and offset. Hi3 renames its asset bundles every patch
and publishes no diff, so a 9.0.0 -> 9.1.0 update downloaded every renamed bundle again. With
the installed version's manifest (``SophonPackage.previous``), a needed chunk is read from
wherever the old version put it, checked against its md5, and only downloaded when that fails.
All builds here are fake and served from localhost.
"""

from __future__ import annotations

import dataclasses
import json
import os
import threading

import pytest
from test_hi3_sophon import BRANCHES_JSON, BUILD_JSON, _build_url, _fetch
from test_sophon import Build, servers  # noqa: F401 - fixture reuse

from nadare.core import sophon
from nadare.core.sources import hoyo

GAME_OLD = r"hi3-[^-/]+-asb"
A = b"".join((f"old chunk {k} ".encode() * 10)[:100] for k in range(4))  # four chunks
B = b"b-chunk-" * 25  # two chunks
C = b"brand new data!" * 20


def _pkg(build, name, previous=None):
    return dataclasses.replace(build.package(name), supersedes=GAME_OLD, previous=previous)


def _install_old(servers, tmp_path, files):  # noqa: F811
    old = Build(files)
    servers(old)
    sophon.sync_package(_pkg(old, "hi3-9.0.0-asb"), tmp_path)
    return old


def _previous_for(old):
    calls: list[str] = []

    def previous(name):
        calls.append(name)
        return old.package(name) if name == "hi3-9.0.0-asb" else None

    previous.calls = calls  # type: ignore[attr-defined]
    return previous


def _update(servers, tmp_path, files, previous):  # noqa: F811
    new = Build(files)
    servers(new)
    sophon.sync_package(_pkg(new, "hi3-9.1.0-asb", previous), tmp_path)
    return new


def test_a_renamed_bundle_is_copied_from_the_old_name_not_downloaded(servers, tmp_path):  # noqa: F811
    old = _install_old(servers, tmp_path, {"asb/old_name.asb": A, "asb/other.asb": B})
    previous = _previous_for(old)
    new = _update(servers, tmp_path, {"asb/new_name.asb": A, "asb/other.asb": B}, previous)
    assert previous.calls == ["hi3-9.0.0-asb"]
    assert new.chunk_requests() == []
    assert (tmp_path / "asb" / "new_name.asb").read_bytes() == A
    # The old name is still pruned once the new version is in place.
    assert not (tmp_path / "asb" / "old_name.asb").exists()


def test_a_chunk_at_another_offset_is_reused_and_only_new_data_is_fetched(servers, tmp_path):  # noqa: F811
    old = _install_old(servers, tmp_path, {"asb/x.asb": A})
    data = A[100:300] + C[:100]  # two old chunks moved to offset 0, one new chunk
    new = _update(servers, tmp_path, {"asb/y.asb": data}, _previous_for(old))
    assert (tmp_path / "asb" / "y.asb").read_bytes() == data
    assert len(new.chunk_requests()) == 1


def test_a_changed_file_takes_chunks_from_another_old_file(servers, tmp_path):  # noqa: F811
    old = _install_old(servers, tmp_path, {"asb/x.asb": A, "asb/y.asb": B})
    data = B + C[:100]  # y.asb exists, so this is the staged path
    new = _update(servers, tmp_path, {"asb/x.asb": data}, _previous_for(old))
    assert (tmp_path / "asb" / "x.asb").read_bytes() == data
    assert len(new.chunk_requests()) == 1


def test_an_old_file_rewritten_by_the_update_still_feeds_the_renamed_one(servers, tmp_path):  # noqa: F811
    # x.asb is both a copy source (its bytes move to z.asb) and a target that changes.
    old = _install_old(servers, tmp_path, {"asb/x.asb": A})
    new = _update(servers, tmp_path, {"asb/x.asb": C, "asb/z.asb": A}, _previous_for(old))
    assert (tmp_path / "asb" / "x.asb").read_bytes() == C
    assert (tmp_path / "asb" / "z.asb").read_bytes() == A
    old_md5s = {sophon.hashlib.md5(A[i : i + 100]).hexdigest() for i in range(0, len(A), 100)}
    fetched = " ".join(new.chunk_requests())
    assert not any(digest in fetched for digest in old_md5s)


def test_a_damaged_old_copy_is_downloaded_instead(servers, tmp_path):  # noqa: F811
    old = _install_old(servers, tmp_path, {"asb/old.asb": A})
    path = tmp_path / "asb" / "old.asb"
    damaged = bytearray(path.read_bytes())
    damaged[150] ^= 0xFF  # the second chunk no longer has its md5
    path.write_bytes(bytes(damaged))
    new = _update(servers, tmp_path, {"asb/new.asb": A}, _previous_for(old))
    assert (tmp_path / "asb" / "new.asb").read_bytes() == A
    assert len(new.chunk_requests()) == 1


def test_a_failed_old_manifest_fetch_downloads_as_before(servers, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sophon.time, "sleep", lambda seconds: None)  # skip the retry backoff
    old = _install_old(servers, tmp_path, {"asb/old.asb": A})
    broken = dataclasses.replace(old.package("x"), manifest_url=old.server.url + "/missing")
    new = _update(servers, tmp_path, {"asb/new.asb": A}, lambda name: broken)
    assert (tmp_path / "asb" / "new.asb").read_bytes() == A
    assert len(new.chunk_requests()) == 4


def test_a_previous_lookup_that_raises_never_fails_the_update(servers, tmp_path):  # noqa: F811
    _install_old(servers, tmp_path, {"asb/old.asb": A})

    def previous(name):
        raise RuntimeError("getBuild said no")

    new = _update(servers, tmp_path, {"asb/new.asb": A}, previous)
    assert (tmp_path / "asb" / "new.asb").read_bytes() == A
    assert len(new.chunk_requests()) == 4


def test_without_an_earlier_ledger_the_previous_build_is_not_asked_for(servers, tmp_path):  # noqa: F811
    old = Build({"asb/old.asb": A})
    servers(old)
    previous = _previous_for(old)
    _update(servers, tmp_path, {"asb/new.asb": A}, previous)
    assert previous.calls == []


def test_an_old_path_that_is_now_a_fifo_is_skipped_without_waiting(servers, tmp_path):  # noqa: F811
    old = _install_old(servers, tmp_path, {"asb/old.asb": A})
    path = tmp_path / "asb" / "old.asb"
    path.unlink()
    os.mkfifo(path)
    errors: list[BaseException] = []

    def run():
        try:
            _update(servers, tmp_path, {"asb/new.asb": A}, _previous_for(old))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(20)
    if worker.is_alive():
        with open(path, "wb"):  # let the stuck reader go before failing
            pass
        pytest.fail("the update waited on a FIFO at an old path")
    assert not errors
    assert (tmp_path / "asb" / "new.asb").read_bytes() == A


def test_an_old_path_that_is_now_a_link_is_not_read(servers, tmp_path):  # noqa: F811
    old = _install_old(servers, tmp_path, {"asb/old.asb": A})
    outside = tmp_path.parent / f"{tmp_path.name}-outside.bin"
    outside.write_bytes(A)
    path = tmp_path / "asb" / "old.asb"
    path.unlink()
    path.symlink_to(outside)
    new = _update(servers, tmp_path, {"asb/new.asb": A}, _previous_for(old))
    assert (tmp_path / "asb" / "new.asb").read_bytes() == A
    assert len(new.chunk_requests()) == 4


# ------------------------------------------------------------------ hoyo
def _with_old_build(fetch, version):
    main = BRANCHES_JSON["data"]["game_branches"][0]["main"]
    old = json.loads(json.dumps(BUILD_JSON))
    for entry in old["data"]["manifests"]:
        entry["manifest"]["id"] = "old_" + entry["manifest"]["id"]
    fetch.routes[_build_url(main) + f"&tag={version}"] = json.dumps(old).encode()


def test_hoyo_packages_find_the_installed_versions_build_by_tag():
    fetch = _fetch()
    _with_old_build(fetch, "9.0.0")
    game, assets = hoyo.resolve("bh3_global", fetch).sophon
    old_assets = assets.previous("hi3-9.0.0-asb")
    old_game = game.previous("hi3-9.0.0")
    assert old_assets.manifest_id == "old_" + assets.manifest_id
    assert old_game.manifest_id == "old_" + game.manifest_id
    assert fetch.calls[-1].endswith("&tag=9.0.0")


def test_hoyo_previous_refuses_a_name_of_another_package_or_an_unsafe_tag():
    fetch = _fetch()
    game, assets = hoyo.resolve("bh3_global", fetch).sophon
    calls = len(fetch.calls)
    assert assets.previous("hi3-9.0.0") is None  # the game package, not the assets
    assert assets.previous("zzz-9.0.0-asb") is None
    assert game.previous("hi3-../x") is None
    assert len(fetch.calls) == calls  # nothing was fetched for these


def test_a_predownload_plan_does_not_look_up_old_builds():
    branches = json.loads(json.dumps(BRANCHES_JSON))
    branch = branches["data"]["game_branches"][0]
    branch["pre_download"] = {**branch["main"], "tag": "9.2.0", "branch": "predownload"}
    plan = hoyo.resolve_predownload("bh3_global", _fetch(branches=branches))
    assert plan is not None and plan.sophon
    assert all(pkg.previous is None for pkg in plan.sophon)


def test_hoyo_previous_works_with_the_default_fetch(monkeypatch):
    """The app resolves without a fetch; the old build must be asked of the default one (#2260)."""
    fetch = _fetch()
    _with_old_build(fetch, "9.0.0")
    monkeypatch.setattr(hoyo, "default_fetch", fetch)
    game, _assets = hoyo.resolve("bh3_global").sophon
    assert game.previous("hi3-9.0.0").manifest_id == "old_" + game.manifest_id
