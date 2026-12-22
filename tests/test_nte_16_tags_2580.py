# SPDX-License-Identifier: GPL-3.0-or-later
"""NTE 1.6 file lists: the non-voice optional tags are part of the game (#2580).

Up to 1.5 the only optional tags were the four voice packs (``pakchunk101``..``104``), so
Nadare planned the base list plus the chosen voice tags. 1.6 drops those tags and ships
two new ones: ``ManageResTag`` (more game paks, and all four voice packs) and ``MoviesTag``
(story movies). NTE plans list the whole install, so a tag left out of the plan is not
only never installed: what an older version installed from it is removed.
"""

from __future__ import annotations

import dataclasses
import hashlib

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends import nte_voices
from nadare.core import directdl as dd
from nadare.core.sources import nte

RES = "https://ntecdn1.perfectworld.com/clientRes/PC_160"
VOICE_EN = "Client/WindowsNoEditor/HT/Content/TagPatchPaks/pakchunk103-Windows.pak"
VOICE_ZH = "Client/WindowsNoEditor/HT/Content/TagPatchPaks/pakchunk101-Windows.pak"
CHUNK6 = "Client/WindowsNoEditor/HT/Content/Paks/pakchunk6-Windows.pak"
MOVIE = "Client/WindowsNoEditor/HT/Content/Movies/FFMpeg_Mana/Story/s1.mp4"
BASE = "Client/WindowsNoEditor/HT/Content/Paks/pakchunk0-Windows.pak"


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def content(path: str) -> bytes:
    return path.rsplit("/", 1)[1].encode()


def res(path: str) -> str:
    data = content(path)
    return f'<Res filename="{path}" filesize="{len(data)}" md5="{md5(data)}"/>'


def tag(name: str, *paths: str) -> str:
    rows = "".join(res(p) for p in paths)
    return f'<BaseVersion tag="{name}"><ResList tag="{name}">{rows}</ResList></BaseVersion>'


def reslist(base: tuple[str, ...], *tags: str) -> str:
    return (
        '<?xml version="1.0" ?>\n<ResList version="9" tag="baseTag">'
        + "".join(res(p) for p in (nte.EXE, *base))
        + "".join(tags)
        + "</ResList>"
    )


#: The 1.6 shape: voices inside ManageResTag, story movies in MoviesTag, no voice tags.
V16 = reslist(
    (BASE,),
    tag("ManageResTag", CHUNK6, VOICE_EN, VOICE_ZH),
    tag("MoviesTag", MOVIE),
)
#: The 1.5 shape: one tag per voice language.
V15 = reslist((BASE,), tag("pakchunk103", VOICE_EN), tag("pakchunk101", VOICE_ZH))


def paths(plan: dd.Plan) -> set[str]:
    return {f.path for f in plan.files} | {m.path for a in plan.archives for m in a.members}


CHOICES = ["none", (), ("pakchunk103",), ("pakchunk103", "pakchunk102"), "all"]


@pytest.mark.parametrize("tags", CHOICES)
def test_the_16_tags_are_planned_whatever_voice_is_chosen(tags):
    planned = paths(nte.plan_from_xml(V16, RES, "1.6.2", tags=tags))
    assert {BASE, CHUNK6, MOVIE, VOICE_EN, VOICE_ZH} <= planned


def test_the_voice_tags_still_follow_the_choice():
    mixed = reslist(
        (BASE,), tag("pakchunk103", VOICE_EN), tag("pakchunk101", VOICE_ZH), tag("MoviesTag", MOVIE)
    )
    english = paths(nte.plan_from_xml(mixed, RES, "9", tags=("pakchunk103",)))
    assert VOICE_EN in english and MOVIE in english and VOICE_ZH not in english
    none = paths(nte.plan_from_xml(mixed, RES, "9", tags="none"))
    assert MOVIE in none and VOICE_EN not in none and VOICE_ZH not in none


def test_a_15_list_plans_as_before():
    english = paths(nte.plan_from_xml(V15, RES, "1.5.12", tags=("pakchunk103",)))
    assert english == {nte.EXE, BASE, VOICE_EN}
    assert paths(nte.plan_from_xml(V15, RES, "1.5.12", tags="none")) == {nte.EXE, BASE}


def test_the_voice_tags_are_the_voice_menus():
    assert nte.VOICE_TAGS == {t for _label, t, _size in nte_voices.LANGUAGES.values()}


@pytest.mark.parametrize("choice", ["en+ja", "en", "zh", "all", "none"])
def test_every_voice_setting_gets_the_whole_16_game(tmp_path, choice):
    from nadare.backends.direct import NteDirectBackend

    ctx = make_context(tmp_path, "direct-nte", {"nte_voice_packs": choice})
    kwargs = NteDirectBackend(ctx).plan_kwargs()
    assert {CHUNK6, MOVIE, VOICE_EN} <= paths(nte.plan_from_xml(V16, RES, "1.6.2", **kwargs))


def _sync(body: str, version: str, dest, tags) -> None:
    plan = nte.plan_from_xml(body, RES, version, tags=tags)
    server = Server({f"/{f.md5}": content(f.path) for f in plan.files})
    try:
        local = dataclasses.replace(
            plan,
            files=tuple(dataclasses.replace(f, url=f"{server.url}/{f.md5}") for f in plan.files),
        )
        dd.sync(local, dest)
    finally:
        server.close()


def test_updating_a_15_install_to_16_keeps_the_voices_and_adds_the_new_files(tmp_path):
    dest = tmp_path / "game"
    _sync(V15, "1.5.12", dest, ("pakchunk103",))
    assert (dest / VOICE_EN).is_file() and not (dest / MOVIE).exists()
    _sync(V16, "1.6.2", dest, ("pakchunk103",))
    for path in (BASE, VOICE_EN, VOICE_ZH, CHUNK6, MOVIE):
        assert (dest / path).read_bytes() == content(path), path


# --- an install a pre-fix Nadare updated to 1.6 is offered the missing files ------------------
# Its version record says 1.6.x, so the version check alone says "up to date". A sync by this
# Nadare marks the record (``nte_full_game``); a 1.6+ record without the mark lacks files.


def _nte(tmp_path, version: str, marked: bool):
    import json

    from nadare.backends.direct import NteDirectBackend

    values = {"install_dir": str(tmp_path / "nte"), "prefix": str(tmp_path / "prefix")}
    backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
    game = backend.install_dir() / nte.EXE
    game.parent.mkdir(parents=True, exist_ok=True)
    game.write_bytes(b"MZ")
    backend._write_version_file(version, "nte")
    path = backend._version_path()
    data = json.loads(path.read_text())
    data["nte_voice_packs"] = "en+ja"
    if marked:
        data[nte_voices.FULL_GAME_KEY] = True
    path.write_text(json.dumps(data))
    backend._write_latest(version)
    return backend


@pytest.fixture
def _own_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


@pytest.mark.parametrize("version", ["1.6.2", "1.7.0", "2.0.1"])
def test_a_16_install_without_the_mark_is_offered_the_missing_files(tmp_path, _own_cache, version):
    status = _nte(tmp_path, version, marked=False).status()
    assert status.data["update_available"] is True
    assert status.data["pending_game_files"] is True
    assert version in status.data["latest_version"]


@pytest.mark.parametrize(("version", "marked"), [("1.6.2", True), ("1.5.12", False)])
def test_a_marked_16_install_or_a_15_install_is_up_to_date(tmp_path, _own_cache, version, marked):
    status = _nte(tmp_path, version, marked).status()
    assert not status.data.get("update_available")


def test_a_finished_sync_marks_the_record(tmp_path, _own_cache):
    from types import SimpleNamespace

    backend = _nte(tmp_path, "1.5.12", marked=False)
    backend._record_synced_version(SimpleNamespace(version="1.6.2", game_tag="nte"))
    assert backend._read_version_file()[nte_voices.FULL_GAME_KEY] is True
    assert not backend.status().data.get("update_available")


def test_the_missing_files_never_block_a_launch(tmp_path, _own_cache, monkeypatch):
    from nadare import launchnotice

    backend = _nte(tmp_path, "1.6.2", marked=False)
    monkeypatch.setattr(backend, "check_update", lambda *a, **k: None)
    assert backend.status().data["update_available"] is True
    assert launchnotice._direct_update_needed(backend, "nte") is None
