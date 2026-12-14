# SPDX-License-Identifier: GPL-3.0-or-later
"""A game started from a Steam shortcut keeps what Steam gave it (#2046).

Steam Input applies the game's controller layout only when Steam's overlay library is in the
game and Steam's own variables reach Proton (``SteamVirtualGamepadInfo`` maps the virtual pad).
The launch allow-list (#1590) dropped them, so on a Steam Deck the buttons kept the desktop
layout. Only a launch Steam started passes them, and ``LD_PRELOAD`` keeps only Steam's overlay
(inside a Steam folder) and gamemode's library; anything else in it is still dropped.
"""

from __future__ import annotations

import pytest

from nadare.core import launchenv, process

STEAM_STARTED = {
    "SteamClientLaunch": "1",
    "SteamGameId": "10609506322887999488",
    "SteamAppId": "0",
    "SteamEnv": "1",
    "SteamOverlayGameId": "10609506322887999488",
    "SteamVirtualGamepadInfo": "/home/deck/.local/share/Steam/config/virtualgamepadinfo.txt",
    "SteamVirtualGamepadInfo_Proton": "1",
    "SteamGenericControllers": "1",
    "SteamNoOverlayUIDrawing": "0",
    "SteamStreaming": "1",
    "SteamStreamingInput": "1",
}
GAME_NAMES = tuple(name for name in STEAM_STARTED if name not in ("SteamGameId", "SteamAppId"))
ACCOUNT = {"SteamUser": "someone", "SteamAppUser": "someone", "Steam3Master": "127.0.0.1:57343"}


@pytest.fixture
def steam_root(tmp_path):
    root = tmp_path / ".local" / "share" / "Steam"
    (root / "steamapps").mkdir(parents=True)
    for folder in ("steamrt64", "steamrt32", "ubuntu12_32", "ubuntu12_64"):
        (root / folder).mkdir()
        (root / folder / "gameoverlayrenderer.so").write_bytes(b"")
    return root


def _overlay(root) -> str:
    return f"{root}/steamrt64/gameoverlayrenderer.so:{root}/steamrt32/gameoverlayrenderer.so"


# ---- Steam's variables -----------------------------------------------------------------
def test_a_launch_steam_started_keeps_steams_game_variables():
    env = launchenv.inherit({**STEAM_STARTED, **ACCOUNT})
    for name in GAME_NAMES:
        assert env.get(name) == STEAM_STARTED[name], name


def test_steam_account_names_are_never_passed():
    env = launchenv.inherit({**STEAM_STARTED, **ACCOUNT})
    assert not set(ACCOUNT) & set(env)


def test_without_steam_starting_it_the_variables_are_still_dropped():
    base = {name: STEAM_STARTED[name] for name in GAME_NAMES if name != "SteamClientLaunch"}
    env = launchenv.inherit(base)
    assert not set(base) & set(env)


def test_steam_game_id_alone_marks_a_steam_launch():
    # Steam's reaper sets SteamGameId for every launch; some clients leave SteamClientLaunch out.
    base = {"SteamGameId": "123", "SteamVirtualGamepadInfo": "/x/virtualgamepadinfo.txt"}
    assert launchenv.inherit(base)["SteamVirtualGamepadInfo"] == "/x/virtualgamepadinfo.txt"


def test_build_env_keeps_them_for_the_game():
    env = process.build_env({}, base={**STEAM_STARTED, "PATH": "/usr/bin"})
    assert env["SteamVirtualGamepadInfo"] == STEAM_STARTED["SteamVirtualGamepadInfo"]
    assert env["SteamOverlayGameId"] == STEAM_STARTED["SteamOverlayGameId"]


# ---- LD_PRELOAD ------------------------------------------------------------------------
def test_steams_overlay_library_reaches_a_steam_started_game(steam_root):
    env = launchenv.inherit({**STEAM_STARTED, "LD_PRELOAD": _overlay(steam_root)})
    assert env["LD_PRELOAD"] == _overlay(steam_root)


def test_older_steam_overlay_folders_count_too(steam_root):
    old = " ".join(
        f"{steam_root}/{folder}/gameoverlayrenderer.so" for folder in ("ubuntu12_32", "ubuntu12_64")
    )
    env = launchenv.inherit({**STEAM_STARTED, "LD_PRELOAD": old})
    assert env["LD_PRELOAD"].split(":") == old.split()


def test_other_preloaded_libraries_are_dropped(steam_root, tmp_path):
    (tmp_path / "hook.so").write_bytes(b"")
    value = f"{tmp_path}/hook.so:{_overlay(steam_root)}:libfoo.so"
    env = launchenv.inherit({**STEAM_STARTED, "LD_PRELOAD": value})
    assert env["LD_PRELOAD"] == _overlay(steam_root)


def test_only_foreign_libraries_leave_no_ld_preload(tmp_path):
    env = launchenv.inherit({**STEAM_STARTED, "LD_PRELOAD": f"{tmp_path}/hook.so"})
    assert "LD_PRELOAD" not in env


def test_an_overlay_name_outside_a_steam_folder_is_dropped(tmp_path):
    fake = tmp_path / "x" / "steamrt64" / "gameoverlayrenderer.so"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(b"")
    env = launchenv.inherit({**STEAM_STARTED, "LD_PRELOAD": str(fake)})
    assert "LD_PRELOAD" not in env


def test_a_dotdot_path_cannot_borrow_a_steam_folder(steam_root, tmp_path):
    sneaky = f"{steam_root}/steamrt64/../../../../evil/gameoverlayrenderer.so"
    env = launchenv.inherit({**STEAM_STARTED, "LD_PRELOAD": sneaky})
    assert "LD_PRELOAD" not in env


def test_the_overlay_is_dropped_when_steam_did_not_start_the_launch(steam_root):
    env = launchenv.inherit({"LD_PRELOAD": _overlay(steam_root)})
    assert "LD_PRELOAD" not in env


@pytest.mark.parametrize(
    "entry",
    ["libgamemodeauto.so.0", "/usr/lib/libgamemodeauto.so.0", "/usr/lib64/libgamemodeauto.so"],
)
def test_gamemoderun_keeps_its_library(entry):
    # `gamemoderun nadare` (or a Steam launch option) preloads it into Nadare.
    env = launchenv.inherit({"LD_PRELOAD": f"{entry}:/tmp/hook.so"})
    assert env["LD_PRELOAD"] == entry


def test_a_gamemode_name_in_a_user_folder_is_dropped(tmp_path):
    env = launchenv.inherit({"LD_PRELOAD": f"{tmp_path}/libgamemodeauto.so.0"})
    assert "LD_PRELOAD" not in env


def test_ld_library_path_is_still_never_inherited(steam_root):
    env = launchenv.inherit({**STEAM_STARTED, "LD_LIBRARY_PATH": str(steam_root)})
    assert "LD_LIBRARY_PATH" not in env



def test_sandbox_exposes_only_the_steam_overlay_files_read_only(steam_root, tmp_path):
    from nadare.core import gamesandbox

    prefix = tmp_path / "prefix"
    prefix.mkdir()
    overlay = steam_root / "steamrt64/gameoverlayrenderer.so"
    link = steam_root / "steamrt32/gameoverlayrenderer.so"
    link.unlink()
    link.symlink_to(tmp_path)
    env = launchenv.inherit({**STEAM_STARTED, "LD_PRELOAD": _overlay(steam_root)})
    argv, _ = gamesandbox.wrap(["true"], env, prefix=prefix)
    at = argv.index(str(overlay))
    assert argv[at - 1 : at + 2] == ["--ro-bind", str(overlay), str(overlay)]
    assert str(steam_root) not in argv and str(tmp_path) not in argv
    argv, _ = gamesandbox.wrap_flatpak(["true"], env, prefix=prefix, env_dir=tmp_path)
    assert f"--sandbox-expose-path-ro={overlay}" in argv
    assert f"--sandbox-expose-path-ro={tmp_path}" not in argv
