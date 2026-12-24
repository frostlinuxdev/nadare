# SPDX-License-Identifier: GPL-3.0-or-later
"""Flatpak Gaming Mode focus and Steam Input rely on umu's steam-mode environment.

In a Flatpak under gamescope with two Xwaylands (``--xwayland-count 2``), pressure-vessel
starts the game through ``flatpak-portal``, so gamescope cannot trace the window's host PID
back to Steam's reaper. ``umu-run`` bridges that gap by setting ``STEAM_GAME`` on the game's
windows on ``:1`` when ``XDG_CURRENT_DESKTOP`` / ``XDG_SESSION_DESKTOP`` is ``gamescope``,
``STEAM_MULTIPLE_XWAYLANDS=1``, ``container=flatpak``, ``PROTON_VERB=waitforexitandrun``,
and the shortcut's app ID reaches umu via ``SteamGameId`` or Steam's shader-cache paths.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends.czn.backend import CznBackend
from nadare.backends.direct import BrownDust2Backend
from nadare.backends.wine import WineBackend
from nadare.core import launchenv, process, protoncmd, sandbox

GAMING_MODE_FLATPAK_ENV = {
    "DISPLAY": ":1",
    "XAUTHORITY": "/run/flatpak/Xauthority",
    "XDG_CURRENT_DESKTOP": "gamescope",
    "XDG_SESSION_DESKTOP": "gamescope",
    "STEAM_MULTIPLE_XWAYLANDS": "1",
    "container": "flatpak",
    "SteamClientLaunch": "1",
    "SteamGameId": "11479078939373076480",
    "SteamAppId": "2672681338",
    "STEAM_COMPAT_TRANSCODED_MEDIA_PATH": (
        "/home/deck/.local/share/Steam/steamapps/shadercache/2672681338"
    ),
    "STEAM_COMPAT_MEDIA_PATH": (
        "/home/deck/.local/share/Steam/steamapps/shadercache/2672681338/fozmediav1"
    ),
    "STEAM_FOSSILIZE_DUMP_PATH": (
        "/home/deck/.local/share/Steam/steamapps/shadercache/2672681338/"
        "fozpipelinesv6/steam_pipeline_cache.foz"
    ),
    "DXVK_STATE_CACHE_PATH": (
        "/home/deck/.local/share/Steam/steamapps/shadercache/2672681338/DXVK_state_cache"
    ),
    "GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0",
    "PATH": "/app/bin:/usr/bin:/bin",
}


def test_launchenv_keeps_umu_steammode_gate_variables():
    env = launchenv.inherit(GAMING_MODE_FLATPAK_ENV)
    for key in (
        "DISPLAY",
        "XAUTHORITY",
        "XDG_CURRENT_DESKTOP",
        "XDG_SESSION_DESKTOP",
        "STEAM_MULTIPLE_XWAYLANDS",
        "container",
        "SteamGameId",
        "SteamAppId",
    ):
        assert env.get(key) == GAMING_MODE_FLATPAK_ENV[key], key


def test_build_and_sanitize_keep_umu_steam_appid_paths():
    env = process.sanitize_game_env(process.build_env(base=GAMING_MODE_FLATPAK_ENV))
    for key in (
        "STEAM_MULTIPLE_XWAYLANDS",
        "XDG_CURRENT_DESKTOP",
        "XDG_SESSION_DESKTOP",
        "container",
        "SteamGameId",
        "DISPLAY",
        "STEAM_COMPAT_TRANSCODED_MEDIA_PATH",
        "STEAM_COMPAT_MEDIA_PATH",
        "STEAM_FOSSILIZE_DUMP_PATH",
        "DXVK_STATE_CACHE_PATH",
    ):
        assert env.get(key) == GAMING_MODE_FLATPAK_ENV[key], key


def test_steam_prefix_still_drops_steam_secrets_and_account_vars():
    base = {
        **GAMING_MODE_FLATPAK_ENV,
        "STEAM_API_KEY": "secret-key",
        "STEAM_ACCESS_TOKEN": "secret-token",
        "SteamUser": "player",
        "SteamAppUser": "player",
        "Steam3Master": "127.0.0.1:57343",
    }
    env = process.sanitize_game_env(process.build_env(base=base))
    assert env["STEAM_MULTIPLE_XWAYLANDS"] == "1"
    for forbidden in (
        "STEAM_API_KEY",
        "STEAM_ACCESS_TOKEN",
        "SteamUser",
        "SteamAppUser",
        "Steam3Master",
    ):
        assert forbidden not in env, forbidden


@pytest.mark.parametrize("backend_cls", [WineBackend, BrownDust2Backend, CznBackend])
def test_proton_backends_preserve_steammode_env_and_leave_proton_verb_unset(
    backend_cls, tmp_path, monkeypatch
):
    for key, value in GAMING_MODE_FLATPAK_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PROTON_VERB", raising=False)
    monkeypatch.setenv("UNRELATED_HOST_VAR", "kept")
    monkeypatch.setenv("UNRELATED_API_TOKEN", "drop-me")
    proton = tmp_path / "proton"
    proton.mkdir()
    profile = {
        "prefix": str(tmp_path / "prefix"),
        "runner": str(proton),
        "secure_mode": False,
    }
    backend = backend_cls(make_context(tmp_path, backend_cls.kind, profile))
    monkeypatch.setattr(protoncmd, "play_speedups", lambda *a, **kw: None)
    monkeypatch.setattr(protoncmd, "note_prefix_upgrade", lambda *a, **kw: None)
    monkeypatch.setattr(protoncmd, "proton_argv", lambda args, **kw: ["umu-run", *args])
    if backend_cls is WineBackend:
        monkeypatch.setattr(backend, "_runner_for_build", lambda _r: proton)
    else:
        monkeypatch.setattr(backend, "resolve_runner", lambda: (proton, "proton"))

    _argv, env = backend._prefix_command(["game.exe"], sandboxed=False)
    assert env["STEAM_MULTIPLE_XWAYLANDS"] == "1"
    assert env["XDG_CURRENT_DESKTOP"] == "gamescope"
    assert env["XDG_SESSION_DESKTOP"] == "gamescope"
    assert env["container"] == "flatpak"
    assert env["DISPLAY"] == ":1"
    assert env["SteamGameId"] == GAMING_MODE_FLATPAK_ENV["SteamGameId"]
    assert "PROTON_VERB" not in env
    assert env["UNRELATED_HOST_VAR"] == "kept"  # outside the Sandbox (#2577)
    assert "UNRELATED_API_TOKEN" not in env


def test_flatpak_resolve_umu_runs_unsandboxed_and_skips_sandboxed(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(protoncmd.umu, "resolve", lambda *a, **kw: "/app/umu-run")
    assert protoncmd.resolve_umu(sandboxed=False) == "/app/umu-run"
    assert protoncmd.resolve_umu(sandboxed=True) is None
