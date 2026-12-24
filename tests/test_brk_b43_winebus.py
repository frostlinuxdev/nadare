# SPDX-License-Identifier: GPL-3.0-or-later

import pytest
from test_launch_quickstart import OFF, _prefix, _reg

from nadare.core import launchenv, protoncmd, steamdeck, winebus


@pytest.fixture
def prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(winebus, "gamepad_connected", lambda: False)
    monkeypatch.setattr(steamdeck, "_read", lambda path: "desktop")
    path = _prefix(tmp_path)
    winebus.set_sdl(path, False)
    return path


@pytest.mark.parametrize("env", [{"SteamClientLaunch": "1"}, {"SteamGameId": "123"}])
def test_steam_restores_sdl_before_virtual_pad_appears(prefix, env):
    note = winebus.prepare(prefix, env)
    assert OFF not in _reg(prefix)
    assert "Steam launch" in note
    assert "quick start" in winebus.prepare(prefix, {})
    assert OFF in _reg(prefix)


@pytest.mark.parametrize(
    "key",
    [
        "SteamVirtualGamepadInfo",
        "SteamVirtualGamepadInfo_Proton",
        "SteamGenericControllers",
        "SteamStreamingInput",
        "SDL_GAMECONTROLLER_ALLOW_STEAM_VIRTUAL_GAMEPAD",
    ],
)
def test_input_signal_without_launch_id(prefix, key):
    note = winebus.prepare(prefix, {key: "1"})
    assert OFF not in _reg(prefix)
    assert "Steam Input" in note and key in note


@pytest.mark.parametrize("product", ["Jupiter", "Galileo", None])
def test_deck_before_evdev(prefix, monkeypatch, product):
    dmi = {"board_vendor": "Valve", "product_name": product}
    monkeypatch.setattr(steamdeck, "_read", lambda path: dmi.get(path.name))
    note = winebus.prepare(prefix, {} if product else {"SteamDeck": "1"})
    assert OFF not in _reg(prefix)
    assert "Steam Deck" in note


def test_flatpak_one_line_no_values_even_with_a_pad(prefix, monkeypatch):
    monkeypatch.setattr(winebus, "gamepad_connected", lambda: True)
    env = launchenv.inherit(
        {
            "FLATPAK_ID": "io.github.frostlinuxdev.Nadare",
            "SteamGameId": "123456789",
            "SteamVirtualGamepadInfo": "/home/雪's pad/hidden\nextra",
            "SteamVirtualGamepadInfo_Proton": "1",
            "SteamGenericControllers": "1",
        }
    )
    log = []
    protoncmd.play_speedups(env, prefix, proton=False, info=log.append)
    assert OFF not in _reg(prefix)
    assert len(log) == 1 and len(log[0].splitlines()) == 1
    assert "Steam launch" in log[0]
    for name in (
        "SteamVirtualGamepadInfo",
        "SteamVirtualGamepadInfo_Proton",
        "SteamGenericControllers",
    ):
        assert name in log[0]
    assert "hidden" not in log[0] and "123456789" not in log[0]


@pytest.mark.parametrize("value", ["0", "1"])
def test_override_wins_over_steam_and_is_logged(prefix, value):
    env = {
        "SteamClientLaunch": "1",
        "SteamVirtualGamepadInfo": "/private/path",
        winebus.ENV_CHOICE: f" {value} ",
    }
    note = winebus.prepare(prefix, env)
    assert (OFF in _reg(prefix)) == (value == "0")
    assert f"{winebus.ENV_CHOICE}={value}" in note
    assert "SteamVirtualGamepadInfo" in note and "/private/path" not in note


def test_empty_and_disabled_hints_do_not_slow_desktop(prefix):
    env = {
        "SteamClientLaunch": "0",
        "SteamGameId": "  ",
        "SteamDeck": "0",
        "SteamVirtualGamepadInfo": "  ",
        "SteamGenericControllers": "0",
        "SDL_GAMECONTROLLER_ALLOW_STEAM_VIRTUAL_GAMEPAD": "0",
        winebus.ENV_CHOICE: "maybe",
    }
    note = winebus.prepare(prefix, env)
    assert "quick start" in note
    assert "SteamGenericControllers" in note
    assert OFF in _reg(prefix)
    env["SteamVirtualGamepadInfo"] = "  /path with spaces/雪  "
    assert "Steam Input" in winebus.prepare(prefix, env)
    assert OFF not in _reg(prefix)


def test_filtered_host_hint_preserves_sdl_without_forwarding_it(prefix, monkeypatch):
    # Steam's game-only names are filtered when a wrapper loses both launch markers.
    hint = "SteamVirtualGamepadInfo"
    monkeypatch.setenv(hint, "/private/path")
    env = launchenv.inherit({hint: "/private/path"})
    assert hint not in env
    log = []
    protoncmd.play_speedups(env, prefix, proton=False, info=log.append)
    assert OFF not in _reg(prefix)
    assert hint in log[0] and "/private/path" not in log[0]
    assert hint not in env
