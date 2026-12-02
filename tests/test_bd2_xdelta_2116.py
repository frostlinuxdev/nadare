# SPDX-License-Identifier: GPL-3.0-or-later
"""#2116: Brown Dust 2 updates by the publisher's chained xdelta3 diffs.

The starter keeps the previous ``.tied`` archive (the inner zip of ``<version>.tied.dat``)
and applies each ``patchs[]`` hop to it with stock ``xdelta3`` (LZMA secondary compression),
then unpacks the result. Nadare only does that when a decoder is on the machine: the system
``xdelta3``. Without it, or when a hop fails, the whole ``<version>.tied.dat`` is downloaded
exactly as before.

The decoder here is a stand-in shell script (``-d -f -s BASE PATCH OUT``), so these tests
prove the chain, the checks and the fallback, not VCDIFF itself; a real ``xdelta3`` applied
one recorded hop is a live probe, not a unit test.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import threading
import time
import zipfile
import zlib
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends.direct_games import BrownDust2Backend
from nadare.core import directdl as dd
from nadare.core import xdelta
from nadare.core.events import Cancel, Cancelled
from nadare.core.sources import bd2

BASE_URL = "https://pc.bd2.pmang.cloud/browndust2starter/games/10000001"
FIXTURE = Path(__file__).parent / "fixtures" / "catalog" / "bd2_game.json"
EXE = "BrownDust II.exe"

V1, V2, V3 = "20261002000", "20261016000", "20261023000"


def crc32(data: bytes) -> str:
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08X}"


def make_zip(files: dict[str, bytes], *, stored: bool = False) -> bytes:
    buffer = io.BytesIO()
    method = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(buffer, "w", method) as archive:
        for name, data in files.items():
            # A fixed time, so the same version always has the same bytes (and CRC).
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = method
            archive.writestr(info, data)
    return buffer.getvalue()


def inner(version: str) -> bytes:
    """The ``.tied`` of a version: the zip of the game files the starter patches."""
    return make_zip({EXE: f"MZ {version}".encode(), "data/a.bin": f"a {version}".encode()},
                    stored=True)


def outer(version: str) -> bytes:
    """The ``.tied.dat`` the publisher serves: a zip wrapping the version's ``.tied``."""
    return make_zip({f"{version}.tied": inner(version)})


def game_document(versions: list[str]) -> dict:
    """A game.json shaped like the recorded one, chained over ``versions``."""
    patchs = []
    for version, following in zip(versions, versions[1:], strict=False):
        payload = b"DIFF" + inner(following)
        patchs.append(
            {
                "version": version,
                "tied_crc": crc32(inner(version)),
                "patch_info": {
                    "diff_crc": crc32(payload),
                    "diff_file": f"/{version}_{following}.diff",
                    "diff_file_size": len(payload),
                    "next_version": following,
                },
            }
        )
    last = versions[-1]
    return {
        "result": 0,
        "download_url": BASE_URL,
        "exe_file": EXE,
        "last_version": last,
        "last_file": {
            "file": f"/{last}.tied.dat",
            "file_size": len(outer(last)),
            "tied_crc": crc32(inner(last)),
            "unziped_size": 4096,
            "version": last,
        },
        "patchs": patchs,
    }


def fetch_document(document: dict):
    return lambda url, headers=None: json.dumps(document).encode()


def fetch_recorded():
    return lambda url, headers=None: FIXTURE.read_bytes()


def served(versions: list[str]) -> dict[str, bytes]:
    objects = {f"/{last}.tied.dat": outer(last) for last in versions[-1:]}
    for version, following in zip(versions, versions[1:], strict=False):
        objects[f"/{version}_{following}.diff"] = b"DIFF" + inner(following)
    return objects


def local(plan: dd.Plan, server: Server) -> dd.Plan:
    """Point every URL the plan downloads at the local test server."""

    def at(url: str) -> str:
        assert url.startswith(BASE_URL + "/"), url
        return server.url + url[len(BASE_URL) :]

    def archive(item: dd.Archive) -> dd.Archive:
        return dataclasses.replace(
            item,
            source=dataclasses.replace(item.source, url=at(item.source.url)),
            parts=tuple(dataclasses.replace(part, url=at(part.url)) for part in item.parts),
        )

    fallback = plan.fallback
    if fallback is not None:
        fallback = dataclasses.replace(
            fallback, archives=tuple(archive(item) for item in fallback.archives)
        )
    return dataclasses.replace(
        plan, archives=tuple(archive(item) for item in plan.archives), fallback=fallback
    )


# ---- a stand-in for xdelta3 -----------------------------------------------------------------

_COPY = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.log"
base=""; patch=""; out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -s) base="$2"; shift 2 ;;
    -d|-f) shift ;;
    *) if [ -z "$patch" ]; then patch="$1"; else out="$1"; fi; shift ;;
  esac
done
tail -c +5 "$patch" > "$out"
"""

_FAIL = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.log"
exit 1
"""

_WRONG = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.log"
base=""; out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -s) base="$2"; shift 2 ;;
    -d|-f) shift ;;
    *) out="$1"; shift ;;
  esac
done
# A valid archive, but the one the hop started from: only the result CRC can tell.
cp "$base" "$out"
"""

_HUGE = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.log"
out=""
for arg in "$@"; do out="$arg"; done
dd if=/dev/zero of="$out" bs=1024 count=256 2>/dev/null
"""

_SLOW = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.log"
out=""
for arg in "$@"; do out="$arg"; done
printf 'x' > "$out"
sleep 5
"""

_GROW = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.log"
out=""
for arg in "$@"; do out="$arg"; done
dd if=/dev/zero of="$out" bs=1024 count=256 2>/dev/null
: > "$0.grew"
i=0
while [ ! -e "$0.release" ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done
sleep 0.5
printf 'x' > "$out"
"""

_SCRIPTS = {
    "copy": _COPY,
    "fail": _FAIL,
    "wrong": _WRONG,
    "huge": _HUGE,
    "slow": _SLOW,
    "grow": _GROW,
}


def fake_decoder(tmp_path: Path, mode: str = "copy") -> Path:
    folder = tmp_path / f"fake-xdelta-{mode}"
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "xdelta3"
    script.write_text(_SCRIPTS[mode])
    script.chmod(0o755)
    return script


def on_path(monkeypatch, folder: Path) -> None:
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ.get("PATH", ""))


def hidden(monkeypatch, tmp_path: Path) -> None:
    """No decoder anywhere on PATH."""
    empty = tmp_path / "no-decoder"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))


# ---- the plan the source builds -------------------------------------------------------------


def test_an_installed_version_with_a_kept_archive_plans_the_chained_diffs(tmp_path, monkeypatch):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    recorded = json.loads(FIXTURE.read_bytes())
    hops = recorded["patchs"]

    plan = bd2.resolve(fetch_recorded(), installed_version="20260812000")

    (archive,) = plan.archives
    assert archive.unwrap == ("xdelta", "zip")
    assert archive.slot == "client"
    assert archive.name == "20261023000.tied.dat"
    assert archive.source.path == "20261023000.tied.dat"
    assert archive.source.url == BASE_URL + "/20261023000.tied.dat"
    assert archive.inner_crc32 is None  # the check is each hop's own result CRC, not the outer
    assert archive.installed_size == recorded["last_file"]["unziped_size"]
    # Every hop from the installed version to the latest, in the publisher's order.
    assert len(archive.parts) == len(hops) == 11
    assert archive.parts[0].path == "20260812000_20260814000.diff"
    assert archive.parts[0].url == BASE_URL + "/20260812000_20260814000.diff"
    assert archive.parts[0].size == hops[0]["patch_info"]["diff_file_size"]
    assert archive.parts[0].crc32 == hops[0]["patch_info"]["diff_crc"]
    assert archive.parts[-1].path == "20261016000_20261023000.diff"
    assert archive.chain is not None
    assert archive.chain.base == ".nadare/keep/20260812000.tied.dat"
    assert archive.chain.base_crc32 == "104C6B75"
    assert archive.keep_as == ".nadare/keep/20261023000.tied.dat"
    # Each hop's result is checked against the tied CRC the next entry names, the last by
    # last_file's.
    assert len(archive.chain.outputs) == 11
    assert archive.chain.outputs[0] == hops[1]["tied_crc"]
    assert archive.chain.outputs[-1] == recorded["last_file"]["tied_crc"]

    size = dd.plan_size(plan)
    assert size.download == sum(hop["patch_info"]["diff_file_size"] for hop in hops)
    assert size.install == recorded["last_file"]["unziped_size"]

    # The whole download is still there to fall back to, and the record it would write is
    # the same one the diff path writes.
    fallback = plan.fallback
    assert fallback is not None
    (full,) = fallback.archives
    assert full.unwrap == ("zip", "zip")
    assert full.parts == ()
    assert full.source.url == archive.source.url
    assert full.keep_as == archive.keep_as
    assert full.inner_crc32 == recorded["last_file"]["tied_crc"]


def test_without_a_decoder_the_full_download_is_planned_and_nothing_kept(tmp_path, monkeypatch):
    hidden(monkeypatch, tmp_path)

    plan = bd2.resolve(fetch_recorded(), installed_version="20260812000")

    (archive,) = plan.archives
    assert archive.unwrap == ("zip", "zip")
    assert archive.parts == ()
    assert archive.keep_as == ""
    assert plan.fallback is None


def test_the_full_plan_keeps_the_archive_only_when_a_decoder_is_here(tmp_path, monkeypatch):
    hidden(monkeypatch, tmp_path)
    (plain,) = bd2.resolve(fetch_recorded()).archives
    assert plain.keep_as == ""

    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    (keeping,) = bd2.resolve(fetch_recorded()).archives
    assert keeping.keep_as == bd2.kept_archive("20261023000")
    assert bd2.kept_archive("20261023000") == ".nadare/keep/20261023000.tied.dat"


@pytest.mark.parametrize("installed", ["20260919000", "20261023000", "20230101000", ""])
def test_a_start_with_no_hop_plans_the_full_download(tmp_path, monkeypatch, installed):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)

    plan = bd2.resolve(fetch_recorded(), installed_version=installed)

    (archive,) = plan.archives
    assert plan.fallback is None
    assert archive.unwrap == ("zip", "zip")
    assert archive.parts == ()


@pytest.mark.parametrize("installed", [None, 20260812000, "../evil"])
def test_an_installed_version_that_is_not_a_version_is_ignored(tmp_path, monkeypatch, installed):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)

    plan = bd2.resolve(fetch_recorded(), installed_version=installed)

    (archive,) = plan.archives
    assert plan.fallback is None
    assert archive.keep_as == bd2.kept_archive("20261023000")  # still kept for the next time
    assert archive.unwrap == ("zip", "zip")


@pytest.mark.parametrize(
    "change",
    [
        {"diff_file_size": 0},
        {"diff_file_size": True},
        {"diff_file_size": "15076669"},
        {"diff_crc": ""},
        {"diff_crc": 5},
        {"diff_file": ""},
        {"diff_file": "../evil.diff"},
        {"diff_file": "/abs.diff\\x"},
        {"next_version": ""},
        {"next_version": 3},
    ],
)
def test_a_hop_the_publisher_broke_is_never_applied(tmp_path, monkeypatch, change):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    document = json.loads(FIXTURE.read_bytes())
    document["patchs"][-1]["patch_info"].update(change)

    plan = bd2.resolve(fetch_document(document), installed_version="20260812000")

    (archive,) = plan.archives
    assert plan.fallback is None
    assert archive.unwrap == ("zip", "zip")


def test_a_patch_list_that_is_not_a_list_plans_the_full_download(tmp_path, monkeypatch):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    document = json.loads(FIXTURE.read_bytes())
    document["patchs"] = "nope"

    plan = bd2.resolve(fetch_document(document), installed_version="20260812000")

    assert plan.fallback is None
    assert plan.archives[0].unwrap == ("zip", "zip")


def test_a_version_that_cannot_be_a_file_name_is_not_used(tmp_path, monkeypatch):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    document = json.loads(FIXTURE.read_bytes())
    document["patchs"][0]["version"] = "../evil"

    plan = bd2.resolve(fetch_document(document), installed_version="../evil")

    (archive,) = plan.archives
    assert plan.fallback is None
    assert archive.unwrap == ("zip", "zip")


def test_the_chain_stops_at_the_latest_version(tmp_path, monkeypatch):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    document = json.loads(FIXTURE.read_bytes())
    ahead = {
        "version": "20261023000",
        "tied_crc": document["last_file"]["tied_crc"],
        "patch_info": {
            "diff_crc": "00000000",
            "diff_file": "/20261023000_20261030000.diff",
            "diff_file_size": 1,
            "next_version": "20261030000",
        },
    }
    document["patchs"].append(ahead)  # a hop past the latest version on offer

    plan = bd2.resolve(fetch_document(document), installed_version="20260812000")

    (archive,) = plan.archives
    assert archive.unwrap == ("xdelta", "zip")
    assert len(archive.parts) == 11
    assert archive.parts[-1].path == "20261016000_20261023000.diff"
    assert archive.chain.outputs[-1] == document["last_file"]["tied_crc"]


def test_a_chain_longer_than_the_cap_is_not_followed(tmp_path, monkeypatch):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    versions = [f"2026{index:04d}000" for index in range(40)]
    assert len(versions) - 1 > bd2._MAX_HOPS  # the fixture must outrun any cap worth having

    plan = bd2.resolve(fetch_document(game_document(versions)), installed_version=versions[0])

    assert plan.fallback is None
    assert plan.archives[0].unwrap == ("zip", "zip")


def test_a_chain_that_loops_back_is_not_followed(tmp_path, monkeypatch):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    document = json.loads(FIXTURE.read_bytes())
    document["patchs"][-1]["patch_info"]["next_version"] = document["patchs"][0]["version"]

    plan = bd2.resolve(fetch_document(document), installed_version="20260812000")

    assert plan.fallback is None
    assert plan.archives[0].unwrap == ("zip", "zip")


# ---- the sync itself ------------------------------------------------------------------------


def test_the_update_applies_every_hop_and_keeps_the_new_archive(tmp_path, monkeypatch):
    script = fake_decoder(tmp_path)
    on_path(monkeypatch, script.parent)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    try:
        plan = local(bd2.resolve(fetch_document(document), installed_version=V1), server)
        dest = tmp_path / "game"
        base = dest / bd2.kept_archive(V1)
        base.parent.mkdir(parents=True)
        base.write_bytes(inner(V1))

        assert dd.sync(plan, dest) == {"downloaded": 1, "skipped": 0}

        assert (dest / EXE).read_bytes() == f"MZ {V3}".encode()
        assert (dest / "data/a.bin").read_bytes() == f"a {V3}".encode()
        assert (dest / bd2.kept_archive(V3)).read_bytes() == inner(V3)
        assert not base.exists()  # only the installed version's archive is kept
        assert not (dest / dd.DL_DIR).exists()  # no hop or step left behind
        # Only the diffs crossed the wire: the full .tied.dat was never asked for.
        assert sorted(server.requests) == sorted([f"/{V1}_{V2}.diff", f"/{V2}_{V3}.diff"])
        assert not any(path.endswith(".tied.dat") for path in server.requests)
        # One decoder run per hop, each given the archive it patches.
        runs = script.with_name("xdelta3.log").read_text().splitlines()
        assert len(runs) == 2
        assert all(run.startswith("-d -f -s ") for run in runs)
        assert runs[0].split(" ")[3] == str(base)
        # The record is the one a full install of this version writes: nothing left to fetch.
        assert dd.plan_missing(plan, dest) == ([], [])
    finally:
        server.close()


def test_a_patched_update_asks_for_room_for_two_results(tmp_path, monkeypatch):
    script = fake_decoder(tmp_path)
    on_path(monkeypatch, script.parent)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    asked: list[int] = []
    monkeypatch.setattr(
        dd.diskspace, "check_space", lambda path, need, margin=0.05: asked.append(need)
    )
    try:
        plan = local(bd2.resolve(fetch_document(document), installed_version=V1), server)
        dest = tmp_path / "game"
        base = dest / bd2.kept_archive(V1)
        base.parent.mkdir(parents=True)
        base.write_bytes(inner(V1))

        dd.sync(plan, dest)
    finally:
        server.close()

    patches = sum(hop["patch_info"]["diff_file_size"] for hop in document["patchs"])
    # The result is the kept ``.tied``, not the smaller outer ``.tied.dat`` the version is
    # served as. The chain's own check comes first; the hop downloads check their own room.
    assert asked[0] == 2 * len(inner(V1)) + patches
    assert len(inner(V1)) > document["last_file"]["file_size"]


def test_a_damaged_kept_archive_falls_back_before_the_decoder_runs(tmp_path, monkeypatch):
    script = fake_decoder(tmp_path)
    on_path(monkeypatch, script.parent)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    try:
        plan = local(bd2.resolve(fetch_document(document), installed_version=V1), server)
        dest = tmp_path / "game"
        base = dest / bd2.kept_archive(V1)
        base.parent.mkdir(parents=True)
        base.write_bytes(inner(V2))  # not the archive the plan says it patches

        assert dd.sync(plan, dest) == {"downloaded": 1, "skipped": 0}

        assert (dest / EXE).read_bytes() == f"MZ {V3}".encode()
        assert any(entry.endswith(f"/{V3}.tied.dat") for entry in server.requests)
        assert not script.with_name("xdelta3.log").exists()
    finally:
        server.close()


def test_the_output_bound_follows_the_kept_archive_not_the_outer_file(tmp_path, monkeypatch):
    script = fake_decoder(tmp_path)
    on_path(monkeypatch, script.parent)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    sizes: list[int] = []
    real = xdelta.limit_for
    monkeypatch.setattr(xdelta, "limit_for", lambda size: sizes.append(size) or real(size))
    try:
        plan = local(bd2.resolve(fetch_document(document), installed_version=V1), server)
        dest = tmp_path / "game"
        base = dest / bd2.kept_archive(V1)
        base.parent.mkdir(parents=True)
        base.write_bytes(inner(V1))

        dd.sync(plan, dest)
    finally:
        server.close()

    assert sizes and sizes[0] == len(inner(V1))
    assert sizes[0] != document["last_file"]["file_size"]


@pytest.mark.parametrize("mode", ["fail", "wrong", "missing"])
def test_a_hop_that_does_not_work_falls_back_to_the_full_download(tmp_path, monkeypatch, mode):
    script = fake_decoder(tmp_path)
    on_path(monkeypatch, script.parent)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    try:
        plan = local(bd2.resolve(fetch_document(document), installed_version=V1), server)
        if mode == "missing":
            hidden(monkeypatch, tmp_path)
        else:
            script.write_text(_SCRIPTS[mode])
            script.chmod(0o755)
        dest = tmp_path / "game"
        base = dest / bd2.kept_archive(V1)
        base.parent.mkdir(parents=True)
        base.write_bytes(inner(V1))

        assert dd.sync(plan, dest) == {"downloaded": 1, "skipped": 0}

        assert (dest / EXE).read_bytes() == f"MZ {V3}".encode()
        assert (dest / bd2.kept_archive(V3)).read_bytes() == inner(V3)
        assert any(entry.endswith(f"/{V3}.tied.dat") for entry in server.requests)
        assert not (dest / dd.DL_DIR).exists()
    finally:
        server.close()


@pytest.mark.parametrize("change", ["keep-as", "outputs", "outside", "base"])
def test_a_malformed_chain_is_refused_before_anything_is_fetched(
    tmp_path, monkeypatch, change
):
    on_path(monkeypatch, fake_decoder(tmp_path).parent)
    server = Server({})
    try:
        plan = local(bd2.resolve(fetch_recorded(), installed_version="20260812000"), server)
        (archive,) = plan.archives
        assert archive.chain is not None
        if change == "keep-as":
            archive = dataclasses.replace(archive, keep_as="")
        elif change == "outputs":
            chain = dataclasses.replace(archive.chain, outputs=archive.chain.outputs[:-1])
            archive = dataclasses.replace(archive, chain=chain)
        elif change == "outside":
            archive = dataclasses.replace(
                archive, keep_as="elsewhere/20261023000.tied.dat"
            )
        else:
            chain = dataclasses.replace(archive.chain, base="../evil.tied.dat")
            archive = dataclasses.replace(archive, chain=chain)
        broken = dataclasses.replace(plan, archives=(archive,), fallback=None)

        with pytest.raises(dd.DirectError):
            dd.sync(broken, tmp_path / "game")

        assert server.requests == []  # refused before a single hop was downloaded
    finally:
        server.close()


def test_a_full_install_keeps_the_archive_of_the_installed_version(tmp_path, monkeypatch):
    script = fake_decoder(tmp_path)
    on_path(monkeypatch, script.parent)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    try:
        plan = local(bd2.resolve(fetch_document(document)), server)
        dest = tmp_path / "game"

        dd.sync(plan, dest)

        kept = dest / bd2.kept_archive(V3)
        assert kept.read_bytes() == inner(V3)
        # The kept file is the .tied of the version, already the next chain's starting point.
        assert crc32(kept.read_bytes()) == document["last_file"]["tied_crc"]
        assert not (dest / dd.DL_DIR).exists()
        assert not script.with_name("xdelta3.log").exists()  # a full install runs no decoder
    finally:
        server.close()


def test_a_full_install_without_a_decoder_behaves_as_before(tmp_path, monkeypatch):
    hidden(monkeypatch, tmp_path)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    try:
        plan = local(bd2.resolve(fetch_document(document)), server)
        dest = tmp_path / "game"

        assert dd.sync(plan, dest) == {"downloaded": 1, "skipped": 0}

        assert (dest / EXE).read_bytes() == f"MZ {V3}".encode()
        assert not (dest / ".nadare" / "keep").exists()
        assert not (dest / dd.DL_DIR).exists()
    finally:
        server.close()


def test_a_symlinked_keep_folder_is_refused(tmp_path, monkeypatch):
    script = fake_decoder(tmp_path)
    on_path(monkeypatch, script.parent)
    document = game_document([V1, V2, V3])
    server = Server(served([V1, V2, V3]))
    try:
        plan = local(bd2.resolve(fetch_document(document)), server)
        dest = tmp_path / "game"
        outside = tmp_path / "outside"
        outside.mkdir()
        (dest / ".nadare").mkdir(parents=True)
        (dest / ".nadare" / "keep").symlink_to(outside, target_is_directory=True)

        with pytest.raises(dd.DirectError):
            dd.sync(plan, dest)

        assert list(outside.iterdir()) == []  # nothing was kept outside the install
    finally:
        server.close()


# ---- the decoder itself ---------------------------------------------------------------------


def test_the_decoder_is_run_with_a_list_and_its_output_is_bounded(tmp_path):
    script = fake_decoder(tmp_path, "huge")
    base = tmp_path / "base.tied"
    base.write_bytes(b"old")
    patch = tmp_path / "hop.diff"
    patch.write_bytes(b"DIFF" + b"new")
    out = tmp_path / "out.tied"

    with pytest.raises(xdelta.XdeltaError):
        xdelta.apply(str(script), base, patch, out, limit=4096)

    assert not out.exists()
    run = script.with_name("xdelta3.log").read_text().splitlines()[0]
    assert run == f"-d -f -s {base} {patch} {out}"


def test_the_output_bound_is_twice_the_expected_result_within_a_ceiling():
    size = 100 << 20

    assert xdelta.limit_for(size) == 2 * size
    assert xdelta.limit_for(1) == 64 << 20  # a small result still gets room to grow
    assert xdelta.limit_for(None) == xdelta.MAX_OUTPUT_BYTES
    assert xdelta.limit_for(1 << 50) == xdelta.MAX_OUTPUT_BYTES


def test_the_decoder_writes_the_hop_result(tmp_path):
    script = fake_decoder(tmp_path)
    base = tmp_path / "base.tied"
    base.write_bytes(b"old")
    patch = tmp_path / "hop.diff"
    patch.write_bytes(b"DIFF" + b"the new archive")
    out = tmp_path / "out.tied"

    xdelta.apply(str(script), base, patch, out, limit=1 << 20)

    assert out.read_bytes() == b"the new archive"


def test_a_growing_result_is_stopped_while_the_decoder_runs(tmp_path):
    script = fake_decoder(tmp_path, "grow")
    base = tmp_path / "base.tied"
    base.write_bytes(b"old")
    patch = tmp_path / "hop.diff"
    patch.write_bytes(b"DIFF" + b"new")
    out = tmp_path / "out.tied"
    failure: list[BaseException] = []

    def run() -> None:
        try:
            xdelta.apply(str(script), base, patch, out, limit=4096)
        except BaseException as exc:  # noqa: BLE001 - carried back to the test thread
            failure.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    grew = script.with_name("xdelta3.grew")
    deadline = time.monotonic() + 5
    while not grew.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    script.with_name("xdelta3.release").write_text("go")
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(failure) == 1
    assert isinstance(failure[0], xdelta.XdeltaError)
    assert not out.exists()


def test_a_result_that_finished_over_the_bound_is_refused(tmp_path, monkeypatch):
    script = fake_decoder(tmp_path, "huge")
    base = tmp_path / "base.tied"
    base.write_bytes(b"old")
    patch = tmp_path / "hop.diff"
    patch.write_bytes(b"DIFF" + b"new")
    out = tmp_path / "out.tied"
    # The decoder exits before the size is measured, so only the check after it can refuse.
    monkeypatch.setattr(
        xdelta, "_wait", lambda process, out, limit, cancel: process.wait() or 0
    )

    with pytest.raises(xdelta.XdeltaError):
        xdelta.apply(str(script), base, patch, out, limit=4096)

    assert not out.exists()


def test_a_decoder_that_fails_is_reported_and_leaves_nothing(tmp_path):
    script = fake_decoder(tmp_path, "fail")
    base = tmp_path / "base.tied"
    base.write_bytes(b"old")
    patch = tmp_path / "hop.diff"
    patch.write_bytes(b"DIFF" + b"new")
    out = tmp_path / "out.tied"

    with pytest.raises(xdelta.XdeltaError):
        xdelta.apply(str(script), base, patch, out, limit=1 << 20)

    assert not out.exists()


def test_cancelling_stops_a_running_decoder(tmp_path):
    script = fake_decoder(tmp_path, "slow")
    base = tmp_path / "base.tied"
    base.write_bytes(b"old")
    patch = tmp_path / "hop.diff"
    patch.write_bytes(b"DIFF" + b"new")
    out = tmp_path / "out.tied"
    cancel = Cancel()

    timer = threading.Timer(0.2, cancel.cancel)
    timer.start()
    try:
        with pytest.raises(Cancelled):
            xdelta.apply(str(script), base, patch, out, limit=1 << 20, cancel=cancel)
    finally:
        timer.cancel()

    assert not out.exists()


# ---- the backend asks for a diff only when it can use one -----------------------------------


def _backend(tmp_path):
    return BrownDust2Backend(make_context(tmp_path, "direct-bd2"))


def test_the_backend_asks_for_the_diffs_only_with_a_kept_archive(tmp_path):
    backend = _backend(tmp_path)
    install = backend.install_dir()
    install.mkdir(parents=True, exist_ok=True)
    backend._write_version_file("20261023000", "bd2")

    assert backend.plan_kwargs() == {}

    kept = install / bd2.kept_archive("20261023000")
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"tied")

    assert backend.plan_kwargs() == {"installed_version": "20261023000"}


def test_repair_always_asks_for_the_full_download(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    install = backend.install_dir()
    kept = install / bd2.kept_archive("20261023000")
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"tied")
    backend._write_version_file("20261023000", "bd2")
    forced: list[bool] = []
    planned: list[dict] = []

    def fake_sync() -> None:
        forced.append(backend._force_full)
        planned.append(backend.plan_kwargs())

    monkeypatch.setattr(backend, "_sync_direct", fake_sync)
    monkeypatch.setattr(backend, "_missing_entries", lambda **kwargs: [])

    backend.repair()

    assert forced == [True]
    assert planned == [{}]  # Repair re-syncs the whole archive, never the patched one


def test_a_kept_archive_without_a_decoder_is_still_the_full_download(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    install = backend.install_dir()
    install.mkdir(parents=True, exist_ok=True)
    backend._write_version_file("20261023000", "bd2")
    kept = install / bd2.kept_archive("20261023000")
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"tied")
    hidden(monkeypatch, tmp_path)

    # The backend only reports what is on disk; the source decides what can be done with it.
    assert backend.plan_kwargs() == {"installed_version": "20261023000"}
    plan = bd2.resolve(fetch_recorded(), installed_version="20261023000")
    assert plan.fallback is None
    assert plan.archives[0].unwrap == ("zip", "zip")
