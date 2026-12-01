# SPDX-License-Identifier: GPL-3.0-or-later
"""#1943: a game folder Steam installed is never written to or deleted by Nadare.

A WuWa, HI3, ZZZ or PGR folder added from a Steam library would otherwise be patched by our
Update or Repair (Steam then sees changed files and re-downloads), or emptied by Remove. Such a
folder sits in ``<library>/steamapps/common/<name>`` and an ``appmanifest_<id>.acf`` in that
``steamapps`` names ``<name>`` as its ``installdir``; Nadare keeps starting the game there.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import direct
from nadare.core import removal, steamowned
from nadare.core.backends import BackendError


def _library(tmp_path: Path, name: str = "Wuthering Waves", *, manifest: bool = True) -> Path:
    """``<library>/steamapps/common/<name>``, with Steam's manifest for it when ``manifest``."""
    steamapps = tmp_path / "SteamLibrary" / "steamapps"
    folder = steamapps / "common" / name
    folder.mkdir(parents=True)
    if manifest:
        (steamapps / "appmanifest_3513350.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"3513350"\n\t"name"\t\t"Wuthering Waves"\n'
            f'\t"installdir"\t\t"{name}"\n}}\n'
        )
    return folder


# ---- detection -------------------------------------------------------------------------
def test_a_folder_steam_installed_is_steams(tmp_path: Path) -> None:
    folder = _library(tmp_path)

    assert steamowned.steam_folder(folder) == folder.resolve()
    assert steamowned.steam_folder(folder / "Wuthering Waves Game") == folder.resolve()


def test_a_folder_without_steams_manifest_is_not_steams(tmp_path: Path) -> None:
    """A leftover, or a folder Nadare itself installed into a Steam library."""
    assert steamowned.steam_folder(_library(tmp_path, manifest=False)) is None


def test_the_manifest_must_name_this_folder(tmp_path: Path) -> None:
    folder = _library(tmp_path)
    other = folder.parent / "Some Other Game"
    other.mkdir()

    assert steamowned.steam_folder(other) is None


def test_the_installdir_match_ignores_case(tmp_path: Path) -> None:
    folder = _library(tmp_path)
    acf = next(folder.parent.parent.glob("appmanifest_*.acf"))
    acf.write_text(acf.read_text().replace('"Wuthering Waves"\n}', '"wuthering waves"\n}'))

    assert steamowned.steam_folder(folder) == folder.resolve()


def test_an_ordinary_folder_is_not_steams(tmp_path: Path) -> None:
    folder = tmp_path / "Games" / "common" / "Wuthering Waves"
    folder.mkdir(parents=True)

    assert steamowned.steam_folder(folder) is None
    assert steamowned.steam_folder(tmp_path / "missing") is None


def test_an_unreadable_manifest_is_not_a_crash(tmp_path: Path) -> None:
    folder = _library(tmp_path, manifest=False)
    (folder.parent.parent / "appmanifest_1.acf").mkdir()  # a folder where a file should be

    assert steamowned.steam_folder(folder) is None


# ---- the backend refuses to write --------------------------------------------------------
def _wuwa(tmp_path: Path, folder: Path) -> direct.WutheringWavesBackend:
    values = {"install_dir": str(folder), "prefix": str(tmp_path / "prefix")}
    backend = direct.WutheringWavesBackend(make_context(tmp_path, "direct-wuwa", values))
    exe = folder / backend.GAME_EXE
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    return backend


def test_install_update_and_repair_are_left_to_steam(tmp_path: Path, monkeypatch) -> None:
    backend = _wuwa(tmp_path, _library(tmp_path))
    monkeypatch.setattr(backend, "_game_running", lambda: False)

    def no_manifest():
        raise AssertionError("nothing may be fetched for a folder Steam manages")

    monkeypatch.setattr(backend, "_load_manifest", no_manifest)

    with pytest.raises(BackendError, match="Steam"):
        backend._sync_direct()


def test_a_folder_nadare_made_in_a_steam_library_still_updates(tmp_path: Path, monkeypatch):
    backend = _wuwa(tmp_path, _library(tmp_path, manifest=False))
    monkeypatch.setattr(backend, "_game_running", lambda: False)

    backend._refuse_if_running("installing, updating or repairing it")  # does not raise


def test_the_status_offers_no_update_or_repair(tmp_path: Path, monkeypatch) -> None:
    backend = _wuwa(tmp_path, _library(tmp_path))
    monkeypatch.setattr(backend, "_read_latest", lambda: {"version": "9.9.9"})
    monkeypatch.setattr(backend, "_read_version_file", lambda: {"version": "1.0.0", "files": {}})

    status = backend.status()

    assert status.data["steam_managed"] is True
    assert status.data["can_repair"] is False
    assert status.data["can_update"] is False
    assert status.data["update_available"] is False
    assert "Steam" in status.message


def test_an_ordinary_install_keeps_update_and_repair(tmp_path: Path, monkeypatch) -> None:
    backend = _wuwa(tmp_path, tmp_path / "Games" / "wuwa")

    status = backend.status()

    assert "steam_managed" not in status.data
    assert status.data["can_repair"] is True


# ---- removal never deletes it ------------------------------------------------------------
def test_remove_never_deletes_a_folder_steam_manages(tmp_path: Path) -> None:
    folder = _library(tmp_path)

    safe, reason = removal.tree_safety({}, "wuwa", folder)

    assert not safe
    assert "Steam" in reason


# ---- nothing is fetched or tidied in the background ----------------------------------------
def _no_fetch(backend, monkeypatch) -> None:
    def fetch(*_a, **_k):
        raise AssertionError("nothing may be fetched into a folder Steam manages")

    monkeypatch.setattr(backend, "_load_manifest", fetch)
    monkeypatch.setattr(type(backend), "predownload_factory", staticmethod(fetch))
    monkeypatch.setattr(backend, "_read_version_file", lambda: {"version": "1.0.0", "files": {}})


def test_preload_is_left_to_steam(tmp_path: Path, monkeypatch) -> None:
    backend = _wuwa(tmp_path, _library(tmp_path))
    _no_fetch(backend, monkeypatch)

    with pytest.raises(BackendError, match="Steam"):
        backend.predownload()


def test_the_background_check_neither_preloads_nor_tidies(tmp_path: Path, monkeypatch) -> None:
    folder = _library(tmp_path)
    backend = _wuwa(tmp_path, folder)
    _no_fetch(backend, monkeypatch)
    monkeypatch.setattr(type(backend), "tidies_retired", True)
    monkeypatch.setattr(backend, "_tidy_allowed", lambda: True)

    backend._refresh_predownload_state()
    backend._tidy_retired_once()

    assert not backend._predownload_state_path().exists()


def test_the_status_offers_no_preload(tmp_path: Path, monkeypatch) -> None:
    backend = _wuwa(tmp_path, _library(tmp_path))
    monkeypatch.setattr(backend, "_read_version_file", lambda: {"version": "1.0.0", "files": {}})
    monkeypatch.setattr(
        backend, "_read_predownload_state", lambda: {"version": "2.0.0", "checked_at": 0}
    )

    status = backend.status()

    assert "predownload_version" not in status.data
    assert "predownload_ready" not in status.data
