# SPDX-License-Identifier: GPL-3.0-or-later
"""#1963: Snowbreak's per-pak diffs from ``manifest.json``.

Seasun's manifest names, for 433 of its 1,701 paks, the md5 of the pak an update was made
from (``base``) and the object that turns it into the new pak (``diff``, ``diffSizeBytes``).
The row is applied through the per-object patcher the Perfect World games already use
(:mod:`nadare.core.lastdiff`), so this suite joins a small manifest to a local server the way
:mod:`tests.test_1961_lastdiff` joins a ``lastdiff.bin``.

``tests/data/hdiffpatch/sb-plain.hdiff`` was made with the reference ``hdiffz`` from a
pak-sized pair in ``tests/data/hdiffpatch/inputs.py``, plain like Seasun's own diffs.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import os
import re
import threading
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.core import directdl as dd
from nadare.core import hpatch, lastdiff
from nadare.core.events import Cancel, Cancelled
from nadare.core.sources import snowbreak

FIX = Path(__file__).parent / "fixtures" / "catalog"
PATCHES = Path(__file__).parent / "data" / "hdiffpatch"
BASE = "https://snowbreak-dl.amazingseasuncdn.com/c34e2650e07e397c7e55e46b3266572c/PC/updates/"
PAK = "Game/Content/Paks/APP_Game_Blueprints_0-WindowsNoEditor.pak"
PLAIN = "Game/Content/Paks/PAK_Game_Blueprints_3-WindowsNoEditor.pak"
EXE = "Game/Binaries/Win64/Game.exe"
VERSION = "3.6.0.187"
EXE_DATA = b"Game.exe\n"
PLAIN_DATA = b"a pak no diff touches\n"
PATCH = (PATCHES / "sb-plain.hdiff").read_bytes()


def _inputs() -> dict[str, bytes]:
    spec = importlib.util.spec_from_file_location("snowbreak_inputs_1963", PATCHES / "inputs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.snowbreak_inputs()


_DATA = _inputs()
OLD = _DATA["sb-old.pak"]
NEW = _DATA["sb-new.pak"]


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def manifest() -> dict:
    return json.loads((FIX / "snowbreak_manifest_diffs.json").read_bytes())


def plan(fields: dict | None = None) -> dd.Plan:
    """The recorded-shape fixture manifest, with one pak's diff fields replaced."""
    body = manifest()
    if fields is not None:
        body["paks"][1].update(fields)
    return snowbreak.resolve(Fetch(json.dumps(body).encode()))


class Fetch:
    def __init__(self, body: bytes):
        self.body = body

    def __call__(self, url, headers=None):
        return self.body


def objects() -> dict[str, bytes]:
    return {
        f"/assets/{md5(EXE_DATA)}": EXE_DATA,
        f"/assets/{md5(OLD)}": OLD,
        f"/assets/{md5(NEW)}": NEW,
        f"/assets/{md5(PATCH)}": PATCH,
        f"/assets/{md5(PLAIN_DATA)}": PLAIN_DATA,
    }


def local(plan_: dd.Plan, server: Server) -> dd.Plan:
    """Point every URL of ``plan_`` (files and patch rows) at the local test server."""

    def at(url: str) -> str:
        assert url.startswith(BASE), url
        return server.url + "/" + url.removeprefix(BASE)

    extra = dict(plan_.extra)
    if lastdiff.EXTRA_KEY in extra:
        extra[lastdiff.EXTRA_KEY] = tuple(
            dataclasses.replace(row, patch=dataclasses.replace(row.patch, url=at(row.patch.url)))
            for row in extra[lastdiff.EXTRA_KEY]
        )
    return dataclasses.replace(
        plan_,
        files=tuple(dataclasses.replace(rf, url=at(rf.url)) for rf in plan_.files),
        extra=extra,
    )


# ---- reading the manifest --------------------------------------------------------------------


def test_a_pak_with_a_diff_gives_one_row_joined_to_its_file():
    planned = plan()
    assert planned.version == VERSION
    rows = planned.extra[lastdiff.EXTRA_KEY]
    assert len(rows) == 1
    row = rows[0]
    assert row.path == PAK
    assert row.new_md5 == md5(NEW) and row.new_size == len(NEW)
    assert row.old_md5 == md5(OLD)
    # Seasun's manifest says which object the diff was made from, not how big it was.
    assert row.old_size is None
    assert row.patch.url == BASE + "assets/" + md5(PATCH)
    assert row.patch.md5 == md5(PATCH) and row.patch.size == len(PATCH)
    assert {rf.path for rf in planned.files} == {EXE, PAK, PLAIN}


def test_a_pak_without_a_diff_gets_no_row():
    planned = plan()
    assert [row.path for row in planned.extra[lastdiff.EXTRA_KEY]] == [PAK]
    by_path = {rf.path: rf for rf in planned.files}
    # The files themselves are still installed whole, as before.
    assert by_path[PLAIN].md5 == md5(PLAIN_DATA) and by_path[PLAIN].size == len(PLAIN_DATA)
    assert by_path[EXE].md5 == md5(EXE_DATA)


def test_an_uppercase_diff_is_lowercased_like_the_pak_hash():
    planned = plan({"base": md5(OLD).upper(), "diff": md5(PATCH).upper()})
    row = planned.extra[lastdiff.EXTRA_KEY][0]
    assert row.old_md5 == md5(OLD)
    assert row.patch.md5 == md5(PATCH)
    assert row.patch.url == BASE + "assets/" + md5(PATCH)


@pytest.mark.parametrize(
    "fields",
    [
        {"diff": "not-an-md5"},
        {"diff": "../" + "0" * 29},
        {"base": "not-an-md5"},
        {"base": ""},
        {"diff": ""},
        {"diffSizeBytes": 0},
        {"diffSizeBytes": -1},
        {"diffSizeBytes": "10052"},
        {"diffSizeBytes": True},
    ],
)
def test_a_diff_field_nadare_cannot_read_only_drops_that_row(fields):
    planned = plan(fields)
    assert lastdiff.EXTRA_KEY not in planned.extra
    assert len(planned.files) == 3


def test_a_manifest_without_diffs_updates_nothing_by_patch(tmp_path):
    body = manifest()
    for pak in body["paks"]:
        pak["base"] = pak["diff"] = ""
        pak["diffSizeBytes"] = 0
    planned = snowbreak.resolve(Fetch(json.dumps(body).encode()))
    assert lastdiff.EXTRA_KEY not in planned.extra
    assert lastdiff.update(planned, tmp_path, "Snowbreak") == 0


# ---- applying a row -------------------------------------------------------------------------


@pytest.fixture()
def installed(tmp_path):
    """An install one version behind, with the new objects and the diff on a local server."""
    server = Server(objects())
    root = tmp_path / "game"
    for path, data in ((EXE, EXE_DATA), (PAK, OLD), (PLAIN, PLAIN_DATA)):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    try:
        yield root, local(plan(), server), server
    finally:
        server.close()


def test_an_installed_base_is_patched_with_only_the_diff(installed):
    root, update, server = installed
    changed = threading.Event()
    outcome = lastdiff.apply(update, root, changed=changed)
    assert outcome.applied == 1 and outcome.skipped == 0
    assert (root / PAK).read_bytes() == NEW
    # The result is the pak the manifest promises, checked by hpatch before it was renamed.
    target = next(rf for rf in update.files if rf.path == PAK)
    assert md5((root / PAK).read_bytes()) == target.md5
    # Only the diff came over the network: the 99,904-byte pak never did.
    assert server.requests == ["/assets/" + md5(PATCH)]
    assert changed.is_set()
    assert dd.plan_missing(update, root) == ([], [])
    assert not (root / dd.STATE_DIR / lastdiff.STAGING).exists()


def test_the_outcome_reports_the_bytes_the_diff_saved(installed):
    root, update, _server = installed
    outcome = lastdiff.apply(update, root)
    assert outcome.downloaded_bytes == len(PATCH)
    assert outcome.saved_bytes == len(NEW) - len(PATCH)
    assert outcome.notes == []


def test_an_installed_file_that_is_not_the_base_downloads_the_whole_pak(installed):
    root, update, server = installed
    other = OLD[:-1] + bytes([OLD[-1] ^ 0xFF])  # the same size, another object
    (root / PAK).write_bytes(other)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert "not the version" in outcome.notes[0]
    assert server.requests == []
    assert (root / PAK).read_bytes() == other
    assert dd.sync(update, root) == {"downloaded": 1, "skipped": 2}
    assert server.requests == ["/assets/" + md5(NEW)]
    assert (root / PAK).read_bytes() == NEW


def test_the_installed_file_is_hashed_whatever_its_size(installed, monkeypatch):
    """The base size is not published, so a file of any size can still be the base."""
    root, update, _server = installed
    (root / PAK).write_bytes(b"another object of another size")
    hashed: list[Path] = []
    real = lastdiff._md5_of

    def spy(path, cancel=None):
        hashed.append(path)
        return real(path, cancel)

    monkeypatch.setattr(lastdiff, "_md5_of", spy)
    outcome = lastdiff.apply(update, root)
    assert hashed == [root / PAK]
    assert outcome.applied == 0 and outcome.skipped == 1


def test_a_diff_that_does_not_match_its_md5_downloads_the_whole_pak(installed):
    root, update, server = installed
    server.objects["/assets/" + md5(PATCH)] = PATCH[:-1] + bytes([PATCH[-1] ^ 0xFF])
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert re.search("(md5|hash) mismatch", outcome.notes[0])
    assert (root / PAK).read_bytes() == OLD
    assert not (root / dd.STATE_DIR / lastdiff.STAGING).exists()
    assert dd.sync(update, root) == {"downloaded": 1, "skipped": 2}
    assert (root / PAK).read_bytes() == NEW


def test_a_diff_that_builds_another_pak_is_not_used(installed):
    root, update, server = installed
    # One literal byte flipped: the diff still runs, but it builds other bytes than the
    # manifest promises, which only the md5 check of the result can catch.
    altered = bytearray(PATCH)
    altered[-1] ^= 0xFF
    server.objects[f"/assets/{md5(bytes(altered))}"] = bytes(altered)
    row = update.extra[lastdiff.EXTRA_KEY][0]
    patch = dataclasses.replace(
        row.patch,
        md5=md5(bytes(altered)),
        size=len(altered),
        url=server.url + f"/assets/{md5(bytes(altered))}",
    )
    update = dataclasses.replace(
        update, extra={**update.extra, lastdiff.EXTRA_KEY: (dataclasses.replace(row, patch=patch),)}
    )
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert (root / PAK).read_bytes() == OLD
    assert dd.sync(update, root) == {"downloaded": 1, "skipped": 2}
    assert (root / PAK).read_bytes() == NEW


def test_not_enough_free_space_skips_the_diff(installed, monkeypatch):
    root, update, server = installed
    monkeypatch.setattr(lastdiff.diskspace, "free_bytes", lambda path: 10)
    outcome = lastdiff.apply(update, root)
    assert outcome.applied == 0 and outcome.skipped == 1
    assert "space" in outcome.notes[0]
    assert server.requests == []
    assert (root / PAK).read_bytes() == OLD


def test_a_cancel_stops_the_update_instead_of_being_a_patch_problem(installed):
    root, update, server = installed
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        lastdiff.apply(update, root, cancel=cancel)
    assert (root / PAK).read_bytes() == OLD
    assert server.requests == []


def test_a_cancel_during_the_diff_is_not_swallowed(installed, monkeypatch):
    root, update, _server = installed
    cancel = Cancel()
    real = hpatch.apply

    def cancel_then_apply(*args, **kwargs):
        cancel.cancel()
        return real(*args, **kwargs)

    monkeypatch.setattr(hpatch, "apply", cancel_then_apply)
    with pytest.raises(Cancelled):
        lastdiff.apply(update, root, cancel=cancel)
    assert (root / PAK).read_bytes() == OLD


def test_the_diff_never_replaces_a_pak_behind_a_link(tmp_path):
    game = tmp_path / "game"
    game.mkdir()
    outside = tmp_path / "outside"
    (outside / "Content" / "Paks").mkdir(parents=True)
    (outside / "Content" / "Paks" / Path(PAK).name).write_bytes(OLD)
    (game / "Game").mkdir()
    os.symlink(outside / "Content", game / "Game" / "Content")  # a linked folder, not a file
    server = Server(objects())
    try:
        outcome = lastdiff.apply(local(plan(), server), game)
        assert outcome.applied == 0 and outcome.skipped == 1
        assert "symlink" in outcome.notes[0]
        assert (outside / "Content" / "Paks" / Path(PAK).name).read_bytes() == OLD
        assert server.requests == []
    finally:
        server.close()


# ---- the backend hook -----------------------------------------------------------------------


def test_the_snowbreak_backend_applies_the_manifest_diffs(tmp_path):
    from nadare.backends import direct_games, direct_patches

    assert issubclass(direct_games.SnowbreakBackend, direct_patches.ObjectPatchMixin)
    game = tmp_path / "game"
    (game / PAK).parent.mkdir(parents=True)
    (game / PAK).write_bytes(OLD)
    server = Server(objects())
    try:
        update = local(plan(), server)
        backend = direct_games.SnowbreakBackend(
            make_context(tmp_path, "direct-snowbreak", {"install_dir": str(game)})
        )
        backend._patch_numbers = {}
        changed = threading.Event()
        assert backend._apply_update_patches(update, "3.6.0.186", changed) == ()
        assert (game / PAK).read_bytes() == NEW
        assert backend._patch_numbers["patch_bytes"] == len(PATCH)
        assert changed.is_set()
    finally:
        server.close()
