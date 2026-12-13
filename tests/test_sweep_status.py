# SPDX-License-Identifier: GPL-3.0-or-later
"""Regression tests for status truth (#290, #291) and
the Steam client install variable (#36)."""

from __future__ import annotations

from pathlib import Path

from _backend_helpers import make_context, write_exe

from nadare.backends import steam as steam_mod
from nadare.backends import wine as wine_mod
from nadare.backends.steam import SteamBackend
from nadare.backends.wine import WineBackend


# ---------------------------------------------------------------------------
# #290: Wine status must notice a missing runtime
# ---------------------------------------------------------------------------
def test_wine_status_without_a_runtime_is_not_installed(tmp_path, monkeypatch):
    """A generic game whose chosen runner is gone is not reported ready.

    (Before 2026-11-13 this was "no system Wine"; generic games now use Proton.)
    """
    game = tmp_path / "game"
    write_exe(game / "game.exe", "MZ")
    ctx = make_context(
        tmp_path,
        "wine",
        {
            "install_dir": str(game),
            "exe_name": "game.exe",
            "prefix": str(tmp_path / "prefix"),
            "runner": str(tmp_path / "deleted-runner"),
        },
    )

    status = WineBackend(ctx).status()
    assert status.state != "installed"
    assert "not found" in status.message


# ---------------------------------------------------------------------------
# #291: Steam status must look at the library for the app manifest
# ---------------------------------------------------------------------------
def _steam_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        steam_mod.shutil,
        "which",
        lambda name: "/usr/bin/steam" if name == "steam" else None,
    )
    return home


def test_steam_status_installed_when_appmanifest_exists(tmp_path, monkeypatch):
    home = _steam_home(tmp_path, monkeypatch)
    steamapps = home / ".local" / "share" / "Steam" / "steamapps"
    steamapps.mkdir(parents=True)
    (steamapps / "appmanifest_730.acf").write_text('"AppState" { "appid" "730" }\n')

    ctx = make_context(tmp_path, "steam", {"steam_app_id": "730"})
    status = SteamBackend(ctx).status()
    assert status.state == "installed"


def test_steam_status_without_manifest_does_not_claim_installed(tmp_path, monkeypatch):
    home = _steam_home(tmp_path, monkeypatch)
    (home / ".local" / "share" / "Steam" / "steamapps").mkdir(parents=True)

    ctx = make_context(tmp_path, "steam", {"steam_app_id": "730"})
    status = SteamBackend(ctx).status()
    assert status.state == "installed"  # still launchable: Steam handles the install
    assert status.data["installed"] is False
    assert "not found in your Steam library" in status.message


def test_steam_status_searches_extra_library_folders(tmp_path, monkeypatch):
    home = _steam_home(tmp_path, monkeypatch)
    steamapps = home / ".local" / "share" / "Steam" / "steamapps"
    steamapps.mkdir(parents=True)
    extra = tmp_path / "extra-library"
    (extra / "steamapps").mkdir(parents=True)
    (extra / "steamapps" / "appmanifest_999.acf").write_text('"AppState" {}\n')
    (steamapps / "libraryfolders.vdf").write_text(
        '"libraryfolders" { "1" { "path" "' + str(extra) + '" } }\n'
    )

    ctx = make_context(tmp_path, "steam", {"steam_app_id": "999"})
    assert SteamBackend(ctx).status().state == "installed"


# ---------------------------------------------------------------------------
# #36: only the Steam *client* may own STEAM_COMPAT_CLIENT_INSTALL_PATH
# ---------------------------------------------------------------------------
def test_wine_proton_launch_does_not_set_the_steam_client_path(tmp_path, monkeypatch):
    game = tmp_path / "game"
    write_exe(game / "game.exe", "MZ")
    proton = tmp_path / "Proton"
    proton.mkdir()
    monkeypatch.setattr(wine_mod.runners, "resolve_runner", lambda value: proton)
    monkeypatch.setattr(
        wine_mod.shutil,
        "which",
        lambda name, *a, **k: "/opt/umu-run" if name == "umu-run" else None,
    )
    ctx = make_context(
        tmp_path,
        "wine",
        {
            "install_dir": str(game),
            "exe_name": "game.exe",
            "prefix": str(tmp_path / "prefix"),
            "runner": "MyProton",
        },
    )
    _argv, env, _prefix, _target = WineBackend(ctx).build()
    assert "STEAM_COMPAT_CLIENT_INSTALL_PATH" not in env
    assert env["STEAM_COMPAT_DATA_PATH"] == str(tmp_path / "prefix")
