# SPDX-License-Identifier: GPL-3.0-or-later
"""A Duet Night Abyss update leaves unchanged files where they are (#2888).

The patch lists files that are the same in both versions, most of the install among them.
Copying those needed as much free space as a second install, for a small download.
"""

from __future__ import annotations

import hashlib
import json

import pytest
import test_dna_incremental as inc

from nadare.backends.direct_games import DnaBackend
from nadare.core import directdl as dd
from nadare.core import diskspace, gamefacts, hdiffsf
from nadare.core.backends import BackendError
from nadare.core.sources import dna

KEPT = "Engine/unchanged.dll"
MOVED = "EM/moved.dll"
MOVED_FROM = "Engine/moved.dll"
GiB = 1024**3


def _patch(checksum: str = "crc32") -> tuple[dict[str, bytes], dict[str, bytes], bytes]:
    old, new, covers = inc._sample_patch_trees()
    blob = inc._make_dir_diff(
        old,
        new,
        old_refs=["EM.exe", "EM/data.pak"],
        new_refs=["EM.exe", "EM/data.pak"],
        same_pairs=[(KEPT, KEPT), (MOVED, MOVED_FROM)],
        covers=covers,
        checksum=checksum,
    )
    return old, new, blob


def _install(root, files):
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _tree(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not p.relative_to(root).parts[0].startswith(".nadare")
    }


def _written(old, new) -> int:
    """What the update writes: the patched files and the moved one."""
    return len(new["EM.exe"]) + len(new["EM/data.pak"]) + len(old[MOVED_FROM])


def _archive(url: str, blob: bytes, *, installed: int, delta=None) -> dd.Archive:
    name = "v17002_to_v18001.hdiff"
    md5 = hashlib.md5(blob).hexdigest()  # noqa: S324
    return dd.Archive(
        name,
        dd.RemoteFile(name, url, len(blob), md5=md5),
        unwrap=("hdiff-delta",),
        slot="client",
        installed_size=installed,
        delta=delta,
    )


@pytest.fixture
def server():
    made = []

    def start(routes):
        made.append(inc.Server(routes))
        return made[-1]

    yield start
    for item in made:
        item.close()


# ---------------------------------------------------------------- applying the patch
def test_apply_dir_can_leave_unchanged_files_in_place(tmp_path):
    old, new, blob = _patch()
    root, out = tmp_path / "old", tmp_path / "out"
    out.mkdir()
    _install(root, old)
    (tmp_path / "p.hdiff").write_bytes(blob)

    members = hdiffsf.apply_dir(tmp_path / "p.hdiff", root, out, in_place=True)

    assert sorted(members) == sorted(new)
    assert not (out / KEPT).exists()
    assert (out / MOVED).read_bytes() == new[MOVED]
    assert (root / KEPT).read_bytes() == old[KEPT]


def test_a_changed_unchanged_file_fails_the_patch_checksum(tmp_path):
    old, _new, blob = _patch()
    root, out = tmp_path / "old", tmp_path / "out"
    out.mkdir()
    _install(root, {**old, KEPT: old[KEPT][::-1]})
    (tmp_path / "p.hdiff").write_bytes(blob)
    with pytest.raises(hdiffsf.HDiffError, match="checksum"):
        hdiffsf.apply_dir(tmp_path / "p.hdiff", root, out, in_place=True)


def test_an_unchanged_file_of_another_size_is_refused(tmp_path):
    """The size is checked for the publisher's checksum type too, which is not computed."""
    old, _new, blob = _patch("fadler64")
    root, out = tmp_path / "old", tmp_path / "out"
    out.mkdir()
    _install(root, {**old, KEPT: old[KEPT] + b"x"})
    (tmp_path / "p.hdiff").write_bytes(blob)
    with pytest.raises(hdiffsf.HDiffError, match="size"):
        hdiffsf.apply_dir(tmp_path / "p.hdiff", root, out, in_place=True)


# ---------------------------------------------------------------- the install
def test_the_update_keeps_the_unchanged_file_itself(tmp_path, server):
    old, new, blob = _patch()
    dest = tmp_path / "game"
    _install(dest, old)
    before = (dest / KEPT).stat()
    s = server({"/d.hdiff": blob})
    plan = dd.Plan(
        "dna",
        "1.8 (18001)",
        archives=(_archive(s.url + "/d.hdiff", blob, installed=sum(map(len, new.values()))),),
        exe="EM.exe",
    )
    assert dd.sync(plan, dest) == {"downloaded": 1, "skipped": 0}

    after = (dest / KEPT).stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    for rel, data in new.items():
        assert (dest / rel).read_bytes() == data
    # The record names the kept file, so it is not taken for a leftover of the old version.
    (record_path,) = (dest / dd.STATE_DIR).rglob("*.done")
    record = json.loads(record_path.read_text())
    assert sorted(record["members"]) == sorted(new)
    assert dd.sync(plan, dest) == {"downloaded": 0, "skipped": 1}
    assert (dest / KEPT).read_bytes() == new[KEPT]


def test_a_kept_file_changed_since_its_install_is_refused(tmp_path, server):
    """Same size, and a checksum type Nadare cannot compute: the install record tells."""
    old, new, blob = _patch("fadler64")
    dest = tmp_path / "game"
    _install(dest, old)
    first = _archive("http://127.0.0.1/none", b"", installed=0)
    dd._write_done(dd.Plan("dna", "1.7 (17002)", archives=(first,)), first, dest, list(old))
    (dest / KEPT).write_bytes(old[KEPT][::-1])
    before = _tree(dest)
    s = server({"/d.hdiff": blob})
    plan = dd.Plan(
        "dna",
        "1.8 (18001)",
        archives=(_archive(s.url + "/d.hdiff", blob, installed=sum(map(len, new.values()))),),
        exe="EM.exe",
    )
    with pytest.raises(dd.DirectError, match="was changed after it was installed"):
        dd.sync(plan, dest)
    assert _tree(dest) == before


# ---------------------------------------------------------------- the space it asks for
def test_a_kept_file_in_a_linked_folder_is_refused(tmp_path, server):
    """It is left where it is, so the merge never looks at its path."""
    old, new, blob = _patch()
    dest = tmp_path / "game"
    _install(dest, old)
    outside = tmp_path / "outside"
    (dest / "Engine").rename(outside)
    (dest / "Engine").symlink_to(outside)
    before = _tree(dest)
    s = server({"/d.hdiff": blob})
    plan = dd.Plan(
        "dna",
        "1.8 (18001)",
        archives=(_archive(s.url + "/d.hdiff", blob, installed=sum(map(len, new.values()))),),
        exe="EM.exe",
    )
    with pytest.raises(dd.DirectError, match="symlink"):
        dd.sync(plan, dest)
    assert _tree(dest) == before


def test_the_space_needed_is_what_the_update_writes(tmp_path):
    old, new, blob = _patch()
    dest = tmp_path / "game"
    _install(dest, old)
    delta = hdiffsf.dir_delta(blob)
    assert delta.moved == (MOVED_FROM,)
    arc = _archive("http://127.0.0.1/none", blob, installed=30 * GiB, delta=delta)
    assert dd.delta_space(arc, dest) == _written(old, new)
    # Without the patch's file list only the publisher's total is known.
    arc = _archive("http://127.0.0.1/none", blob, installed=30 * GiB)
    assert dd.delta_space(arc, dest) == 30 * GiB


def test_an_update_fits_beside_a_large_unchanged_install(tmp_path, monkeypatch, server):
    old, new, blob = _patch()
    dest = tmp_path / "game"
    _install(dest, old)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _p: 1 * GiB)
    s = server({"/d.hdiff": blob})
    arc = _archive(s.url + "/d.hdiff", blob, installed=30 * GiB, delta=hdiffsf.dir_delta(blob))
    dd.sync(dd.Plan("dna", "1.8 (18001)", archives=(arc,), exe="EM.exe"), dest)
    assert (dest / "EM.exe").read_bytes() == new["EM.exe"]


def test_a_patch_that_rewrites_a_large_file_still_needs_its_room(tmp_path, monkeypatch, server):
    old, _new, blob = _patch()
    dest = tmp_path / "game"
    _install(dest, old)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _p: 1 * GiB)
    s = server({"/d.hdiff": blob})
    delta = dd.DirDelta(new_size=26 * GiB)
    arc = _archive(s.url + "/d.hdiff", blob, installed=30 * GiB, delta=delta)
    with pytest.raises(BackendError) as info:
        dd.sync(dd.Plan("dna", "1.8 (18001)", archives=(arc,), exe="EM.exe"), dest)
    assert info.value.code == 4
    assert not s.requests


def test_a_disk_filled_during_the_download_keeps_install_and_patch(tmp_path, monkeypatch, server):
    old, _new, blob = _patch()
    dest = tmp_path / "game"
    _install(dest, old)
    s = server({"/d.hdiff": blob})
    monkeypatch.setattr(diskspace, "free_bytes", lambda _p: 0 if s.requests else GiB)
    arc = _archive(s.url + "/d.hdiff", blob, installed=30 * GiB, delta=hdiffsf.dir_delta(blob))
    with pytest.raises(BackendError) as info:
        dd.sync(dd.Plan("dna", "1.8 (18001)", archives=(arc,), exe="EM.exe"), dest)
    assert info.value.code == 4
    assert _tree(dest) == old
    assert [p for p in (dest / dd.DL_DIR).rglob("*") if p.is_file()]


# ---------------------------------------------------------------- the plan and the page
def _routes(blob: bytes) -> tuple[dict[str, bytes], str]:
    routes = inc._inc_routes()
    folder = inc.PKG + "1.8/18001/v17002_to_v18001/"
    return routes, folder + "v17002_to_v18001.hdiff"


def test_the_plan_reads_the_patch_file_list():
    _old, _new, blob = _patch("fadler64")
    routes, url = _routes(blob)
    asked = []

    def fetch(address, headers=None):
        if address == url:
            asked.append(dict(headers or {}))
            return blob
        return routes[address]

    (arc,) = dna.resolve(fetch, installed_build="17002").archives
    assert arc.delta == hdiffsf.dir_delta(blob)
    assert len(asked) == 1 and asked[0]["Range"].startswith("bytes=0-")


@pytest.mark.parametrize("answer", [None, b"", b"<html>", b"HDIFF19&zstd&fadler64\0\x01"])
def test_an_unreadable_file_list_does_not_stop_the_update(answer):
    routes, url = _routes(b"")

    def fetch(address, headers=None):
        if address == url:
            if answer is None:
                raise dd.DirectError("HTTP 416")
            return answer
        return routes[address]

    (arc,) = dna.resolve(fetch, installed_build="17002").archives
    assert arc.unwrap == ("hdiff-delta",)
    assert arc.delta is None


def test_the_page_and_the_error_ask_for_the_same_room(tmp_path, monkeypatch):
    old, new, blob = _patch()
    backend = DnaBackend(inc.make_context(tmp_path, "direct-dna", {}))
    dest = backend.install_dir()
    _install(dest, old)
    backend._write_version_file("1.7 (17002)", "dna")
    arc = _archive("http://127.0.0.1:9/d", blob, installed=30 * GiB, delta=hdiffsf.dir_delta(blob))
    plan = dd.Plan(
        "dna",
        "1.8 (18001)",
        archives=(arc,),
        extra={"incremental": True, "installed_size": 30 * GiB},
    )
    need = backend._published_sizes(plan)["disk_bytes"]
    assert need == len(blob) + _written(old, new)
    line = gamefacts.update_size_line({"update_disk_bytes": need, "update_download_bytes": 1})
    assert diskspace.human_size(diskspace.free_needed(need)) in line

    asked = []

    def check(_path, needed, *a, **k):
        asked.append(needed)
        raise BackendError("full", code=4)

    monkeypatch.setattr(diskspace, "check_space", check)
    with pytest.raises(BackendError):
        dd.sync(plan, dest)
    assert asked == [need]
