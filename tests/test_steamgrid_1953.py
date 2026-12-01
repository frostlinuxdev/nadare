# SPDX-License-Identifier: GPL-3.0-or-later
"""#1953: grid artwork for Nadare's non-Steam Steam shortcuts.

Steam shows a grey capsule for a non-Steam shortcut until its ``config/grid`` folder holds
files named after the shortcut's appid (``<appid>p.png``, ``<appid>_hero.png``,
``<appid>_logo.png`` and the wide ``<appid>.png``). These tests cover the appid, the file
names, the ownership marker (a user's own image is never overwritten) and the wiring in
:mod:`nadare.core.shortcuts`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core import shortcuts, steamgrid

EXE = '"/opt/nadare.AppImage"'
# crc32('"/opt/nadare.AppImage"' + "Game One") = 0x4A6F63A9, with the non-Steam high bit
# 0x80000000 set.
APPID = 3396297641  # 0xCA6F63A9


@pytest.fixture(autouse=True)
def steam_closed(monkeypatch):
    monkeypatch.setattr(shortcuts, "steam_running", lambda: False)


def _vdf(tmp_path: Path) -> Path:
    path = tmp_path / "userdata" / "42" / "config" / "shortcuts.vdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _image(tmp_path: Path, name: str, data: bytes = b"art") -> Path:
    folder = tmp_path / "art"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


# ---- the appid ------------------------------------------------------------------------
def test_shortcut_appid_matches_steam() -> None:
    assert steamgrid.shortcut_appid(EXE, "Game One") == APPID


# ---- writing the grid -----------------------------------------------------------------
def test_write_grid_names_and_places_every_kind(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    art = {
        "cover": _image(tmp_path, "cover.png", b"cover"),
        "hero": _image(tmp_path, "hero.jpg", b"hero"),
        "logo": _image(tmp_path, "logo.png", b"logo"),
        "header": _image(tmp_path, "header.jpg", b"header"),
    }

    written = steamgrid.write_grid(vdf, APPID, art)

    grid = vdf.parent / "grid"
    assert set(written) == {
        grid / f"{APPID}p.png",
        grid / f"{APPID}_hero.jpg",
        grid / f"{APPID}_logo.png",
        grid / f"{APPID}.jpg",
    }
    assert (grid / f"{APPID}p.png").read_bytes() == b"cover"
    assert (grid / f"{APPID}_hero.jpg").read_bytes() == b"hero"
    assert (grid / f"{APPID}_logo.png").read_bytes() == b"logo"
    assert (grid / f"{APPID}.jpg").read_bytes() == b"header"
    assert not any(path.is_symlink() for path in written)


def test_the_wide_image_falls_back_to_the_hero(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    hero = _image(tmp_path, "hero.png", b"hero")

    steamgrid.write_grid(vdf, APPID, {"hero": hero})

    grid = vdf.parent / "grid"
    assert (grid / f"{APPID}_hero.png").read_bytes() == b"hero"
    assert (grid / f"{APPID}.png").read_bytes() == b"hero"


def test_missing_art_writes_nothing_and_does_not_raise(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)

    assert steamgrid.write_grid(vdf, APPID, {"cover": None, "hero": tmp_path / "gone.png"}) == []

    assert not (vdf.parent / "grid").exists()


def test_one_unwritable_image_does_not_stop_the_others(tmp_path: Path, monkeypatch) -> None:
    vdf = _vdf(tmp_path)
    real_write = steamgrid.atomicfile.write

    def flaky(path, data, **kwargs):
        if Path(path).name.endswith("p.png"):
            raise OSError("disk full")
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(steamgrid.atomicfile, "write", flaky)

    written = steamgrid.write_grid(
        vdf,
        APPID,
        {"cover": _image(tmp_path, "cover.png"), "hero": _image(tmp_path, "hero.png")},
    )

    grid = vdf.parent / "grid"
    assert written == [grid / f"{APPID}_hero.png", grid / f"{APPID}.png"]


def test_an_unsupported_image_format_is_skipped(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)

    assert steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.webp")}) == []


def test_a_users_own_grid_image_is_left_alone(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    grid = vdf.parent / "grid"
    grid.mkdir(parents=True)
    mine = grid / f"{APPID}p.png"
    mine.write_bytes(b"my own cover")

    written = steamgrid.write_grid(
        vdf,
        APPID,
        {
            "cover": _image(tmp_path, "cover.png", b"nadare cover"),
            "hero": _image(tmp_path, "hero.png", b"hero"),
        },
    )

    assert mine.read_bytes() == b"my own cover"
    assert written == [grid / f"{APPID}_hero.png", grid / f"{APPID}.png"]


def test_a_grid_image_nadare_wrote_is_updated(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.png", b"old")})

    cover = _image(tmp_path, "cover.png", b"new")
    steamgrid.write_grid(vdf, APPID, {"cover": cover})

    assert (vdf.parent / "grid" / f"{APPID}p.png").read_bytes() == b"new"


# ---- removing the grid ----------------------------------------------------------------
def test_remove_grid_deletes_only_files_nadare_wrote(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    grid = vdf.parent / "grid"
    grid.mkdir(parents=True)
    mine = grid / f"{APPID}_logo.png"
    mine.write_bytes(b"my own logo")
    steamgrid.write_grid(
        vdf,
        APPID,
        {
            "cover": _image(tmp_path, "cover.png"),
            "hero": _image(tmp_path, "hero.png"),
        },
    )

    removed = steamgrid.remove_grid(vdf, APPID)

    assert set(removed) == {
        grid / f"{APPID}p.png",
        grid / f"{APPID}_hero.png",
        grid / f"{APPID}.png",
    }
    assert not (grid / f"{APPID}p.png").exists()
    assert mine.read_bytes() == b"my own logo"
    assert steamgrid.remove_grid(vdf, APPID) == []


def test_remove_grid_without_a_marker_keeps_everything(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    grid = vdf.parent / "grid"
    grid.mkdir(parents=True)
    mine = grid / f"{APPID}p.png"
    mine.write_bytes(b"my own cover")

    assert steamgrid.remove_grid(vdf, APPID) == []
    assert mine.read_bytes() == b"my own cover"


# ---- the shortcuts.py wiring ----------------------------------------------------------
def test_add_steam_shortcut_writes_the_profile_art(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    profiles = {
        "one": {
            "title": "Game One",
            "cover": str(_image(tmp_path, "cover.png", b"cover")),
            "hero": str(_image(tmp_path, "hero.jpg", b"hero")),
        }
    }

    assert shortcuts.add_steam_shortcut(
        vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles
    )

    grid = vdf.parent / "grid"
    assert (grid / f"{APPID}p.png").read_bytes() == b"cover"
    assert (grid / f"{APPID}_hero.jpg").read_bytes() == b"hero"
    assert (grid / f"{APPID}.jpg").read_bytes() == b"hero"  # the wide image is the hero


def test_no_profiles_means_no_grid(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)

    assert shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')])

    assert not (vdf.parent / "grid").exists()


def test_an_unwritable_grid_folder_does_not_stop_the_shortcut(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    (vdf.parent / "grid").write_bytes(b"not a folder")
    cover = _image(tmp_path, "cover.png")
    profiles = {"one": {"title": "Game One", "cover": str(cover)}}

    assert steamgrid.write_grid(vdf, APPID, {"cover": cover}) == []
    assert shortcuts.add_steam_shortcut(
        vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles
    )

    entries = shortcuts.vdf_loads(vdf.read_bytes(), strict=True)
    assert [entry["AppName"] for entry in entries] == ["Game One"]


def test_a_repaired_shortcut_keeps_its_appid_and_its_art(tmp_path: Path) -> None:
    """Steam names a shortcut by its stored ``appid``; a new title must not orphan the art."""
    vdf = _vdf(tmp_path)
    cover = _image(tmp_path, "cover.png", b"cover")
    profiles = {"one": {"title": "Old Name", "cover": str(cover)}}
    shortcuts.add_steam_shortcut(vdf, "one", "Old Name", [EXE.strip('"')], profiles=profiles)
    old_id = steamgrid.shortcut_appid(EXE, "Old Name")
    grid = vdf.parent / "grid"
    assert (grid / f"{old_id}p.png").exists()

    profiles["one"]["title"] = "New Name"
    assert shortcuts.add_steam_shortcut(
        vdf, "one", "New Name", [EXE.strip('"')], profiles=profiles
    )

    assert _stored_ids(vdf) == [old_id]
    assert (grid / f"{old_id}p.png").read_bytes() == b"cover"
    assert not (grid / f"{steamgrid.shortcut_appid(EXE, 'New Name')}p.png").exists()


def _stored_ids(vdf: Path) -> list[int]:
    entries = shortcuts.vdf_loads(vdf.read_bytes(), strict=True)
    return [int(entry["appid"]) & 0xFFFFFFFF for entry in entries]


def _set_stored_id(vdf: Path, appid: int | None) -> None:
    entries = shortcuts.vdf_loads(vdf.read_bytes(), strict=True)
    for entry in entries:
        if appid is None:
            entry.pop("appid", None)
        else:
            entry["appid"] = appid - (1 << 32) if appid >= 1 << 31 else appid
    vdf.write_bytes(shortcuts.vdf_dumps(entries))


def test_a_new_shortcut_stores_the_appid_its_art_is_named_after(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    profiles = {"one": {"title": "Game One", "cover": str(_image(tmp_path, "c.png", b"c"))}}

    assert shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles)

    assert _stored_ids(vdf) == [APPID]
    assert (vdf.parent / "grid" / f"{APPID}p.png").read_bytes() == b"c"


def test_the_art_follows_the_appid_steam_stored(tmp_path: Path) -> None:
    """Steam may have given the entry its own id; the art must be named after that one."""
    vdf = _vdf(tmp_path)
    assert shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')])
    steams = 0x9A3B5C7D
    _set_stored_id(vdf, steams)

    profiles = {"one": {"title": "Game One", "cover": str(_image(tmp_path, "c.png", b"c"))}}
    shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles)

    grid = vdf.parent / "grid"
    assert (grid / f"{steams}p.png").read_bytes() == b"c"
    assert not (grid / f"{APPID}p.png").exists()
    assert _stored_ids(vdf) == [steams]


def test_an_old_entry_without_an_appid_keeps_the_one_steam_computed(tmp_path: Path) -> None:
    """An entry an older Nadare wrote has no ``appid``: Steam used crc(Exe + AppName) of the
    values it had, so a rename stores that id before the title changes."""
    vdf = _vdf(tmp_path)
    assert shortcuts.add_steam_shortcut(vdf, "one", "Old Name", [EXE.strip('"')])
    _set_stored_id(vdf, None)

    shortcuts.add_steam_shortcut(vdf, "one", "New Name", [EXE.strip('"')])

    assert _stored_ids(vdf) == [steamgrid.shortcut_appid(EXE, "Old Name")]


def test_remove_steam_shortcut_removes_its_grid(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    profiles = {"one": {"title": "Game One", "cover": str(_image(tmp_path, "cover.png"))}}
    shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles)
    grid = vdf.parent / "grid"
    mine = grid / f"{APPID}_logo.png"
    mine.write_bytes(b"my own logo")
    assert (grid / f"{APPID}p.png").exists()

    assert shortcuts.remove_steam_shortcut(vdf, "one")

    assert not (grid / f"{APPID}p.png").exists()
    assert mine.read_bytes() == b"my own logo"


def test_a_shortcut_made_before_grid_art_gets_it_on_the_next_add(tmp_path: Path) -> None:
    """An unchanged entry still returns False, but its missing art is filled in."""
    vdf = _vdf(tmp_path)
    assert shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')])
    grid = vdf.parent / "grid"
    assert not (grid / f"{APPID}p.png").exists()

    profiles = {"one": {"title": "Game One", "cover": str(_image(tmp_path, "c.png", b"c"))}}
    assert not shortcuts.add_steam_shortcut(
        vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles
    )
    assert (grid / f"{APPID}p.png").read_bytes() == b"c"


def test_a_refreshed_title_keeps_the_appid_and_the_art(tmp_path: Path, monkeypatch) -> None:
    vdf = _vdf(tmp_path)
    cover = str(_image(tmp_path, "c.png", b"c"))
    profiles = {"one": {"title": "Game One", "cover": cover}}
    assert shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles)
    monkeypatch.setattr(shortcuts, "find_steam_shortcut_files", lambda: [vdf])

    renamed = {"one": {"title": "Game Two", "cover": cover}}
    assert shortcuts.refresh_steam_shortcuts(renamed)["updated"] == [vdf]

    grid = vdf.parent / "grid"
    assert _stored_ids(vdf) == [APPID]
    assert (grid / f"{APPID}p.png").read_bytes() == b"c"
    assert not (grid / f"{steamgrid.shortcut_appid(EXE, 'Game Two')}p.png").exists()


def test_a_refresh_that_drops_a_deleted_game_drops_its_grid(tmp_path: Path, monkeypatch) -> None:
    vdf = _vdf(tmp_path)
    profiles = {
        "one": {"title": "Game One", "cover": str(_image(tmp_path, "c.png", b"c"))},
        "two": {"title": "Game Two"},
    }
    assert shortcuts.add_steam_shortcut(vdf, "one", "Game One", [EXE.strip('"')], profiles=profiles)
    monkeypatch.setattr(shortcuts, "find_steam_shortcut_files", lambda: [vdf])

    assert shortcuts.refresh_steam_shortcuts({"two": profiles["two"]})["removed"]
    assert not (vdf.parent / "grid" / f"{APPID}p.png").exists()
