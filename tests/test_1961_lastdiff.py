# SPDX-License-Identifier: GPL-3.0-or-later
"""#1961: per-object update patches from a ResList's ``lastdiff.bin`` (ToF and NTE).

The patch objects in ``tests/data/hdiffpatch`` were made with the reference ``hdiffz``; this
suite joins them to a synthetic ResList the way the publishers' ``lastdiff.bin`` rows are
joined to theirs.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import io
import os
import re
import threading
import zipfile
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.core import directdl as dd
from nadare.core import hpatch, lastdiff
from nadare.core.events import Cancel, Cancelled
from nadare.core.sources import nte

FIX = Path(__file__).parent / "fixtures" / "catalog"
PATCHES = Path(__file__).parent / "data" / "hdiffpatch"

ROOT = "https://ntecdn1.perfectworld.com/clientRes/PC_140"
PATCH = (PATCHES / "p-small.hdiff").read_bytes()
OTHER_PATCH = (PATCHES / "p-none.hdiff").read_bytes()


def _inputs() -> dict[str, bytes]:
    spec = importlib.util.spec_from_file_location("lastdiff_inputs_1961", PATCHES / "inputs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.inputs()


_INPUTS = _inputs()
OLD = _INPUTS["small-old.bin"]
NEW = _INPUTS["small-new.bin"]


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def object_path(data: bytes) -> str:
    return f"/Res/{md5(data)[0]}/{md5(data)}.{len(data)}"


def reslist(*objects: tuple[str, bytes]) -> str:
    rows = "".join(
        f'<Res filename="{path}" filesize="{len(data)}" md5="{md5(data)}"/>'
        for path, data in objects
    )
    return '<?xml version="1.0" ?>\n<ResList version="9" tag="baseTag">' + rows + "</ResList>"


def patch_xml(*rows: tuple[bytes, bytes, bytes]) -> str:
    """A ``PatchList`` whose rows turn the first object into the second through the third."""
    body = "".join(
        f'<Patch oldfile="{md5(old)}.{len(old)}" newfile="{md5(new)}.{len(new)}" '
        f'patch="{md5(patch)}.{len(patch)}" v="aaaaaa"/>'
        for old, new, patch in rows
    )
    return '<?xml version="1.0" ?>\n<PatchList>' + body + "</PatchList>"


def plan(xml: str, version: str = "9", diff: str | None = None) -> dd.Plan:
    return nte.plan_from_xml(xml, ROOT, version, patches=diff)


def local(plan: dd.Plan, server: Server) -> dd.Plan:
    """Point every URL of ``plan`` (files and patch rows) at the local test server."""

    def at(url: str) -> str:
        return server.url + url.removeprefix(ROOT)

    extra = dict(plan.extra)
    if lastdiff.EXTRA_KEY in extra:
        extra[lastdiff.EXTRA_KEY] = tuple(
            dataclasses.replace(row, patch=dataclasses.replace(row.patch, url=at(row.patch.url)))
            for row in extra[lastdiff.EXTRA_KEY]
        )
    return dataclasses.replace(
        plan, files=tuple(dataclasses.replace(rf, url=at(rf.url)) for rf in plan.files), extra=extra
    )


# ---- reading the publisher's patch list ------------------------------------------------------


def test_the_real_feed_yields_patch_rows_joined_to_its_objects():
    with zipfile.ZipFile(io.BytesIO((FIX / "nte_ResList.bin.zip").read_bytes())) as archive:
        xml = nte.decode_container(archive.read("ResList.bin"), "3000001")
        diff = nte.decode_container(archive.read("lastdiff.bin"), "3000001")
    planned = nte.plan_from_xml(xml, ROOT, "1.4.9", patches=diff)
    rows = planned.extra[lastdiff.EXTRA_KEY]
    by_path = {rf.path: rf for rf in planned.files}
    assert len(rows) == 270  # 36 direct edges and the history that can reach them
    assert sum(row.new_md5 == by_path[row.path].md5 for row in rows) == 36
    sources = {(row.path, row.old_md5, row.old_size) for row in rows}
    assert len({row.path for row in rows}) == 9
    for row in rows:
        target = by_path[row.path]
        if row.new_md5 == target.md5:
            assert row.new_size == target.size
        else:
            assert (row.path, row.new_md5, row.new_size) in sources
        assert row.patch.url == f"{ROOT}/Res/{row.patch.md5[0]}/{row.patch.md5}.{row.patch.size}"
        assert len(row.old_md5) == 32 and row.old_size > 0 and row.patch.size > 0


def test_a_row_whose_new_object_this_version_does_not_have_is_dropped():
    diff = patch_xml((OLD, NEW, PATCH), (OLD, OLD + b"other", PATCH))
    rows = plan(reslist(("Data/a.bin", NEW)), diff=diff).extra[lastdiff.EXTRA_KEY]
    assert [(row.path, row.new_md5) for row in rows] == [("Data/a.bin", md5(NEW))]


def test_a_row_nadare_cannot_read_is_skipped_and_the_rest_kept():
    good = (
        f'<Patch oldfile="{md5(OLD)}.{len(OLD)}" newfile="{md5(NEW)}.{len(NEW)}" '
        f'patch="{md5(PATCH)}.{len(PATCH)}" v="aaaaaa"/>'
    )
    broken = [
        f'<Patch oldfile="not-a-hash.1" newfile="{md5(NEW)}.{len(NEW)}" '
        f'patch="{md5(PATCH)}.{len(PATCH)}"/>',
        f'<Patch oldfile="{md5(OLD)}.-1" newfile="{md5(NEW)}.{len(NEW)}" '
        f'patch="{md5(PATCH)}.{len(PATCH)}"/>',
        f'<Patch oldfile="{md5(OLD)}.{len(OLD)}" patch="{md5(PATCH)}.{len(PATCH)}"/>',
        "<Patch/>",
    ]
    diff = '<?xml version="1.0" ?>\n<PatchList>' + "".join(broken) + good + "</PatchList>"
    rows = plan(reslist(("Data/a.bin", NEW)), diff=diff).extra.get(lastdiff.EXTRA_KEY, ())
    assert [(row.path, row.old_md5) for row in rows] == [("Data/a.bin", md5(OLD))]


@pytest.mark.parametrize(
    "diff",
    [
        "not xml at all",
        "<ResList/>",
        '<!DOCTYPE x [<!ENTITY a "b">]><PatchList/>',
    ],
)
def test_a_foreign_or_hostile_patch_list_is_refused(diff):
    files = nte.plan_from_xml(reslist(("Data/a.bin", NEW)), ROOT, "9").files
    with pytest.raises(dd.DirectError):
        lastdiff.parse(diff, ROOT, files)


def test_a_patch_list_from_a_plain_http_root_is_refused():
    with pytest.raises(dd.DirectError):
        lastdiff.parse(patch_xml((OLD, NEW, PATCH)), "http://ntecdn1.example/x", ())


# ---- applying a row --------------------------------------------------------------------------


@pytest.fixture()
def installed(tmp_path):
    """An install of the old object, with the patch and the new object on a local server."""
    server = Server({object_path(OLD): OLD, object_path(NEW): NEW, object_path(PATCH): PATCH})
    root = tmp_path / "install"
    before = local(plan(reslist(("Data/a.bin", OLD)), "8"), server)
    try:
        dd.sync(before, root)
        assert (root / "Data" / "a.bin").read_bytes() == OLD
        update = local(
            plan(reslist(("Data/a.bin", NEW)), "9", patch_xml((OLD, NEW, PATCH))), server
        )
        assert update.extra[lastdiff.EXTRA_KEY]
        yield root, update, server
    finally:
        server.close()


def test_a_patch_row_updates_the_installed_object_without_its_full_object(installed):
    root, update, server = installed
    changed = threading.Event()
    before = len(server.requests)
    outcome = lastdiff.apply(update, root, changed=changed)
    assert outcome.applied == 1 and outcome.skipped == 0
    assert (root / "Data" / "a.bin").read_bytes() == NEW
    assert server.requests[before:] == [object_path(PATCH)]
    assert changed.is_set()
    assert dd.plan_missing(update, root) == ([], [])
    assert not (root / dd.STATE_DIR / lastdiff.STAGING).exists()


def test_the_outcome_reports_the_bytes_the_patch_saved(installed):
    root, update, _server = installed
    outcome = lastdiff.apply(update, root)
    assert outcome.downloaded_bytes == len(PATCH)
    assert outcome.saved_bytes == len(NEW) - len(PATCH)
    assert outcome.notes == []


def test_the_row_of_the_installed_version_is_the_one_used(installed):
    root, update, server = installed
    rows = update.extra[lastdiff.EXTRA_KEY]
    stranger = dataclasses.replace(
        rows[0],
        old_md5=md5(b"an object this install never had"),
        old_size=len(b"an object this install never had"),
        patch=dataclasses.replace(
            rows[0].patch,
            md5=md5(OTHER_PATCH),
            size=len(OTHER_PATCH),
            url=server.url + object_path(OTHER_PATCH),
        ),
    )
    server.objects[object_path(OTHER_PATCH)] = OTHER_PATCH
    rows = (stranger, *rows)
    update = dataclasses.replace(update, extra={**update.extra, lastdiff.EXTRA_KEY: rows})
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 1
    assert (root / "Data" / "a.bin").read_bytes() == NEW


def test_an_installed_file_that_is_not_the_patch_source_is_left_alone(installed):
    root, update, server = installed
    other = OLD[:-1] + b"X"  # same size, another object
    (root / "Data" / "a.bin").write_bytes(other)
    before = len(server.requests)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert "not the version" in outcome.notes[0]
    assert (root / "Data" / "a.bin").read_bytes() == other
    assert server.requests[before:] == []


def test_an_installed_file_of_another_size_is_not_hashed(installed, monkeypatch):
    root, update, _server = installed
    (root / "Data" / "a.bin").write_bytes(b"tiny")

    def fail(path, cancel=None):
        raise AssertionError("hashed a file no row was made from")

    monkeypatch.setattr(lastdiff, "_md5_of", fail)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1


def test_a_missing_object_is_left_to_the_whole_download(installed):
    root, update, server = installed
    (root / "Data" / "a.bin").unlink()
    before = len(server.requests)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert server.requests[before:] == []


def test_an_object_that_is_already_current_downloads_nothing(installed):
    root, update, server = installed
    (root / "Data" / "a.bin").write_bytes(NEW)
    before = len(server.requests)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.current == 1
    assert outcome.notes == ["Data/a.bin: already up to date"]
    assert server.requests[before:] == []


def test_a_patch_that_does_not_match_its_md5_replaces_nothing(installed):
    root, update, server = installed
    server.objects[object_path(PATCH)] = PATCH[:-1] + bytes([PATCH[-1] ^ 0xFF])
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert re.search("(md5|hash) mismatch", outcome.notes[0])
    assert (root / "Data" / "a.bin").read_bytes() == OLD
    assert not (root / dd.STATE_DIR / lastdiff.STAGING).exists()


def test_a_patch_that_builds_another_object_is_not_used(installed):
    root, update, server = installed
    # One literal byte flipped: the diff still runs, but it builds other bytes than the
    # ResList promises, which only the md5 check of the result can catch.
    altered = bytearray(PATCH)
    altered[-1] ^= 0xFF
    server.objects[object_path(PATCH)] = bytes(altered)
    server.objects[object_path(bytes(altered))] = bytes(altered)
    patch = dataclasses.replace(
        update.extra[lastdiff.EXTRA_KEY][0].patch,
        md5=md5(bytes(altered)),
        size=len(altered),
        url=server.url + object_path(bytes(altered)),
    )
    row = dataclasses.replace(update.extra[lastdiff.EXTRA_KEY][0], patch=patch)
    update = dataclasses.replace(update, extra={**update.extra, lastdiff.EXTRA_KEY: (row,)})
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert (root / "Data" / "a.bin").read_bytes() == OLD


def test_not_enough_free_space_skips_the_patch(installed, monkeypatch):
    root, update, server = installed
    monkeypatch.setattr(lastdiff.diskspace, "free_bytes", lambda path: 10)
    before = len(server.requests)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert "space" in outcome.notes[0]
    assert server.requests[before:] == []
    assert (root / "Data" / "a.bin").read_bytes() == OLD


def test_a_cancel_stops_the_update_instead_of_being_a_patch_problem(installed):
    root, update, _server = installed
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        lastdiff.apply(update, root, cancel=cancel)
    assert (root / "Data" / "a.bin").read_bytes() == OLD


def test_a_cancel_during_the_patch_is_not_swallowed_as_a_patch_problem(installed, monkeypatch):
    """The cancel arrives after the download, inside the applier, and must still be raised."""
    root, update, _server = installed
    cancel = Cancel()
    real = hpatch.apply

    def cancel_then_apply(*args, **kwargs):
        cancel.cancel()
        return real(*args, **kwargs)

    monkeypatch.setattr(hpatch, "apply", cancel_then_apply)
    with pytest.raises(Cancelled):
        lastdiff.apply(update, root, cancel=cancel)
    assert (root / "Data" / "a.bin").read_bytes() == OLD


def test_a_row_for_a_path_this_plan_no_longer_lists_is_ignored(installed):
    root, update, server = installed
    gone = dataclasses.replace(update.extra[lastdiff.EXTRA_KEY][0], path="Data/removed.bin")
    update = dataclasses.replace(update, extra={**update.extra, lastdiff.EXTRA_KEY: (gone,)})
    before = len(server.requests)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == outcome.skipped == outcome.current == 0
    assert server.requests[before:] == []


def test_the_patch_never_replaces_a_file_behind_a_link(tmp_path):
    game = tmp_path / "game"
    game.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.bin").write_bytes(OLD)
    os.symlink(outside, game / "Data")  # a linked folder, not a linked file
    server = Server({object_path(PATCH): PATCH})
    try:
        update = local(
            plan(reslist(("Data/a.bin", NEW)), "9", patch_xml((OLD, NEW, PATCH))), server
        )
        outcome = lastdiff.apply(update, game)
        assert outcome.applied == 0 and outcome.skipped == 1
        assert "symlink" in outcome.notes[0]
        assert (outside / "a.bin").read_bytes() == OLD
    finally:
        server.close()


def test_hpatch_is_the_applier_the_module_uses(installed, monkeypatch):
    """No second HDIFF13 implementation: an applied row goes through :func:`hpatch.apply`."""
    root, update, _server = installed
    calls = []
    real = hpatch.apply

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(hpatch, "apply", spy)
    lastdiff.apply(update, root)
    assert len(calls) == 1
    assert calls[0][1]["new_md5"] == md5(NEW)


# ---- the whole-file sync that always follows --------------------------------------------------


def test_a_failed_patch_still_downloads_the_whole_object(installed):
    root, update, server = installed
    (root / "Data" / "a.bin").write_bytes(OLD[:-1] + b"X")
    outcome = lastdiff.apply(update, root)
    assert outcome.skipped == 1
    before = len(server.requests)
    assert dd.sync(update, root) == {"downloaded": 1, "skipped": 0}
    assert server.requests[before:] == [object_path(NEW)]
    assert (root / "Data" / "a.bin").read_bytes() == NEW


# ---- the backend hook ------------------------------------------------------------------------


def test_the_backend_applies_the_patch_list_before_the_whole_file_sync(tmp_path):
    from nadare.backends import direct_tof

    game = tmp_path / "game"
    (game / "Data").mkdir(parents=True)
    (game / "Data" / "a.bin").write_bytes(OLD)
    server = Server({object_path(PATCH): PATCH})
    try:
        update = local(
            plan(reslist(("Data/a.bin", NEW)), "9", patch_xml((OLD, NEW, PATCH))), server
        )
        backend = direct_tof.TofBackend(
            make_context(tmp_path, "direct-tof", {"install_dir": str(game)})
        )
        backend._patch_numbers = {}
        changed = threading.Event()
        assert backend._apply_update_patches(update, "8", changed) == ()
        assert (game / "Data" / "a.bin").read_bytes() == NEW
        assert backend._patch_numbers["patch_bytes"] == len(PATCH)
        assert changed.is_set()
    finally:
        server.close()


def test_both_perfect_world_backends_apply_the_patch_list():
    from nadare.backends import direct_games, direct_patches, direct_tof

    assert issubclass(direct_tof.TofBackend, direct_patches.ObjectPatchMixin)
    assert issubclass(direct_games.NteDirectBackend, direct_patches.ObjectPatchMixin)


def test_a_plan_without_patch_rows_still_reaches_the_other_patch_kind(tmp_path):
    """The mixin only takes over for a plan that has rows; the base hook stays reachable."""
    from nadare.backends import direct_tof
    from nadare.core import kuropatch

    backend = direct_tof.TofBackend(
        make_context(tmp_path, "direct-tof", {"install_dir": str(tmp_path / "game")})
    )
    emitted: list[str] = []
    backend.ctx.emit = lambda event: emitted.append(str(event.message))
    backend._patch_numbers = {}
    plan_without_rows = dd.Plan("tof", "9", extra={kuropatch.EXTRA_KEY: {}})
    assert backend._apply_update_patches(plan_without_rows, "8", threading.Event()) == ()
    assert any("no update patch" in line for line in emitted)
