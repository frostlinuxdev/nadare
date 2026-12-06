# SPDX-License-Identifier: GPL-3.0-or-later
"""A sandboxed Genshin launch whose only processes are the wrappers and Proton's script is not
"running" (#2241).

The Flatpak wrapper, the wait shell and Proton's Python script all carry ``GenshinImpact.exe`` as
an argument and the prefix in their environment from the first second. Only a process whose own
executable is the game counts (#2163); Wine's ``steam.exe`` stub with the game on its command
line does not either.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends.wine import _query_matches
from nadare.core.backends import get

GAME = "/home/u/.var/app/io.github.frostlinuxdev.Nadare/data/nadare/profiles/genshin/install"


@pytest.fixture
def query(tmp_path):
    prefix = tmp_path / "prefix"
    profile = {"prefix": str(prefix)}
    backend = get("direct-genshin")(make_context(tmp_path, "direct-genshin", profile))
    write_exe(backend.install_dir() / "GenshinImpact.exe")
    return backend._started_query(), str(prefix)


def _env(prefix: str) -> dict[str, str]:
    return {"WINEPREFIX": f"{prefix}/pfx", "STEAM_COMPAT_DATA_PATH": prefix}


@pytest.mark.parametrize(
    "argv",
    [
        ["flatpak-spawn", "--sandbox", "--", "/bin/sh", "-c", "...", f"{GAME}/GenshinImpact.exe"],
        [
            "/bin/sh",
            "-c",
            "...",
            "nadare-wait",
            "wineserver",
            "proton",
            "run",
            f"{GAME}/GenshinImpact.exe",
        ],
        ["python3", "/runners/Proton 11.0/proton", "run", f"{GAME}/GenshinImpact.exe"],
        ["/runners/dwproton-11.0-17-x86_64/proton", "run", f"{GAME}/GenshinImpact.exe"],
        [f"C:\\windows\\system32\\steam.exe Z:{GAME}/GenshinImpact.exe"],
    ],
)
def test_a_wrapper_carrying_the_game_is_not_the_game(query, argv):
    started, prefix = query
    assert started.require_name
    assert not _query_matches(started, argv, _env(prefix))


def test_the_game_itself_is_running(query):
    started, prefix = query
    argv = ["Z:\\home\\u\\games\\GenshinImpact.exe"]
    assert _query_matches(started, argv, _env(prefix))
