# SPDX-License-Identifier: GPL-3.0-or-later
"""#2857: an update keeps voice packs the player never chose to drop.

NTE 1.6 first came with all four languages. Settings writes the default choice whenever any
option is saved, so "English and Japanese" in the config does not mean that somebody picked it.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends.direct import NteDirectBackend
from nadare.core.gameversion import VERSION_FILE
from nadare.core.sources import nte

ZH, JA, EN, KO = ("pakchunk101", "pakchunk102", "pakchunk103", "pakchunk104")
PAKS = "Client/WindowsNoEditor/HT/Content/TagPatchPaks"


@pytest.fixture(autouse=True)
def _own_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def _backend(
    tmp_path: Path,
    saved: str | None,
    recorded: str | None,
    on_disk: tuple[str, ...] = (ZH, JA, EN, KO),
    edition: str = nte.UHD,
) -> NteDirectBackend:
    values = {
        "install_dir": str(tmp_path / "nte"),
        "prefix": str(tmp_path / "prefix"),
        "nte_edition": edition,
    }
    if saved is not None:
        values["nte_voice_packs"] = saved
    backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
    root = tmp_path / "nte" / nte.EDITIONS[edition][0]
    paks = root / PAKS
    paks.mkdir(parents=True)
    game = root / nte.EXE
    game.parent.mkdir(parents=True, exist_ok=True)
    game.write_bytes(b"MZ")
    for pack in on_disk:
        (paks / f"{pack}140-Windows_0_P.pak").write_bytes(b"x")
    record = {"version": "1.6.2", "tag": nte.EDITIONS[edition][2], "nte_full_game": True}
    if recorded is not None:
        record["nte_voice_packs"] = recorded
    (root / VERSION_FILE).write_text(json.dumps(record))
    return backend


def _tags(backend: NteDirectBackend) -> set[str]:
    tags = backend.plan_kwargs()["tags"]
    if isinstance(tags, str):
        return {"all": {ZH, JA, EN, KO}, "none": set()}[tags]
    return set(tags)


@pytest.mark.parametrize("saved", [None, "en+ja"])
@pytest.mark.parametrize("recorded", [None, "en+ja", "en"])
@pytest.mark.parametrize("edition", [nte.UHD, nte.HD])
def test_the_default_keeps_packs_nobody_chose_to_drop(tmp_path, saved, recorded, edition):
    assert _tags(_backend(tmp_path, saved, recorded, edition=edition)) == {ZH, JA, EN, KO}


def test_only_packs_that_are_there_are_kept(tmp_path):
    assert _tags(_backend(tmp_path, None, "en+ja", (JA, EN, KO))) == {JA, EN, KO}


def test_a_new_install_gets_only_the_default(tmp_path):
    assert _tags(_backend(tmp_path, None, None, ())) == {JA, EN}


@pytest.mark.parametrize("recorded", [None, "en+ja", "ko"])
def test_one_picked_language_removes_the_others(tmp_path, recorded):
    assert _tags(_backend(tmp_path, "ko", recorded)) == {KO}


@pytest.mark.parametrize(("recorded", "left"), [("all", {JA, EN}), ("ko", {ZH, JA, EN})])
def test_going_back_to_the_default_drops_what_was_picked_before(tmp_path, recorded, left):
    assert _tags(_backend(tmp_path, "en+ja", recorded)) == left


def test_none_and_all_stay_exact(tmp_path):
    assert _backend(tmp_path / "a", "none", "en+ja").plan_kwargs()["tags"] == "none"
    assert _backend(tmp_path / "b", "all", "en+ja").plan_kwargs()["tags"] == "all"


def test_a_kept_pack_is_no_update_by_itself(tmp_path):
    backend = _backend(tmp_path, None, "en+ja")
    backend._write_latest("1.6.2")
    assert "pending_voice_packs" not in backend.status().data
