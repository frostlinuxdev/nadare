# SPDX-License-Identifier: GPL-3.0-or-later
"""Art the player set in Steam is kept (audit 11-30, P10 F4).

Steam writes a custom cover to the same ``<appid>p.png`` Nadare copied. The marker said the name
was Nadare's, so the next add/refresh overwrote the player's art and removing the shortcut
deleted it. The marker now also records what Nadare wrote; a file that changed since is the
player's: it is left alone and leaves the marker.
"""

from __future__ import annotations

import json
from pathlib import Path

from test_steamgrid_1953 import APPID, _image, _vdf

from nadare.core import steamgrid


def _cover(vdf: Path) -> Path:
    return vdf.parent / "grid" / f"{APPID}p.png"


def test_a_cover_the_player_replaced_is_not_overwritten(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.png", b"nadare")})
    _cover(vdf).write_bytes(b"chosen in steam")

    written = steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.png", b"v2")})

    assert _cover(vdf).read_bytes() == b"chosen in steam"
    assert _cover(vdf) not in written


def test_a_cover_the_player_replaced_survives_removing_the_shortcut(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    steamgrid.write_grid(
        vdf,
        APPID,
        {"cover": _image(tmp_path, "cover.png"), "hero": _image(tmp_path, "hero.png")},
    )
    _cover(vdf).write_bytes(b"chosen in steam")

    removed = steamgrid.remove_grid(vdf, APPID)

    assert _cover(vdf).read_bytes() == b"chosen in steam"
    assert _cover(vdf) not in removed
    assert not (vdf.parent / "grid" / f"{APPID}_hero.png").exists()  # still Nadare's: removed


def test_nadare_s_own_unchanged_cover_is_still_updated(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.png", b"one")})
    steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.png", b"two")})
    steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.png", b"three")})
    assert _cover(vdf).read_bytes() == b"three"


def test_a_marker_from_an_older_build_still_owns_its_files(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    grid = vdf.parent / "grid"
    grid.mkdir(parents=True)
    _cover(vdf).write_bytes(b"old build art")
    (grid / f".nadare-{APPID}.json").write_text(json.dumps({"files": [f"{APPID}p.png"]}))

    steamgrid.write_grid(vdf, APPID, {"cover": _image(tmp_path, "cover.png", b"new")})

    assert _cover(vdf).read_bytes() == b"new"
