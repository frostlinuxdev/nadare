# SPDX-License-Identifier: GPL-3.0-or-later
"""Repair and Update never remove the packs Silver Palace downloads itself (#2405).

At first start the game fetches about 10.7 GB of resource packs into ``Saved/SDK_Temp`` and
unpacks them into its folder. Those files were never in Nadare's file list, so the prune (which
removes only what Nadare's own earlier list installed and the new one dropped) must leave them.
"""

from __future__ import annotations

import pytest
from test_directdl_prune import md5, server  # noqa: F401 - fixture reuse

from nadare.core import directdl as dd

#: Files the game writes itself (names seen on a real install, 2026-12-11).
GAME_FILES = (
    "SilverPalace/Saved/SDK_Temp/DLC-1.0.0.17-Common-002.zip.temp",
    "SilverPalace/Content/Paks/BaseSpecial-1.0.0.17-Base1-002.pak",
    "SilverPalace/Content/Paks/Normal-1.0.0.10-002.pak",
)


def _plan(srv, version, names):
    files = tuple(
        dd.RemoteFile(name, srv.url + "/" + name, len(srv.blobs[name]), md5=md5(srv.blobs[name]))
        for name in names
    )
    return dd.Plan("SilverPalace", version, files=files, prune_files=True)


def _serve(server, blobs):  # noqa: F811
    srv = server({"/" + name: blob for name, blob in blobs.items()})
    srv.blobs = blobs
    return srv


@pytest.mark.parametrize("second", ["1.0.0.0", "1.0.0.1"], ids=["repair", "update"])
def test_a_resync_keeps_the_games_own_packs(server, tmp_path, second):  # noqa: F811
    blobs = {
        "SilverPalace.exe": b"MZ game",
        "SilverPalace/Content/Paks/pakchunk0-Windows.pak": b"base pak",
        "SilverPalace/Binaries/Win64/old.dll": b"dropped later",
    }
    srv = _serve(server, blobs)
    dd.sync(_plan(srv, "1.0.0.0", blobs), tmp_path)
    for name in GAME_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"made by the game")

    kept = [name for name in blobs if not name.endswith("old.dll")]
    dd.sync(_plan(srv, second, kept), tmp_path)

    for name in GAME_FILES:
        assert (tmp_path / name).read_bytes() == b"made by the game", name
    assert not (tmp_path / "SilverPalace/Binaries/Win64/old.dll").exists()
    base = tmp_path / "SilverPalace/Content/Paks/pakchunk0-Windows.pak"
    assert base.read_bytes() == b"base pak"
