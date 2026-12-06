# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P04 F1 and F5 (#2015): a writer and a reader in the game folder followed links.

F1: a predownload runs while the game runs, and its chunk cache lives in the game folder the game
can write. A link planted at ``<chunk>.part`` made the chunk body land on the link's target.

F5: ``read_czn_version`` read the game's UPF with a plain ``read_text``: a FIFO there blocked
status, Find games and the support report, and a link or a huge file was read whole.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from nadare.core import gameversion, sophon

CHUNK = sophon.ChunkEntry(
    name="0123456789abcdef_0123456789abcdef", md5="", offset=0, size=4, csize=4, cmd5=""
)


# ---- F1: the predownload cache ------------------------------------------------------------
def test_a_planted_part_link_is_replaced_not_followed(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    (cache / f"{CHUNK.name}.part").symlink_to(outside)

    sophon._store_chunk(cache, CHUNK, b"body")

    assert outside.read_text() == "keep me"
    assert (cache / CHUNK.name).read_bytes() == b"body"
    assert not (cache / CHUNK.name).is_symlink()
    assert not (cache / f"{CHUNK.name}.part").exists()


def test_a_stale_part_file_is_overwritten(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / f"{CHUNK.name}.part").write_bytes(b"old and longer")
    sophon._store_chunk(cache, CHUNK, b"body")
    assert (cache / CHUNK.name).read_bytes() == b"body"


# ---- F5: CZN's version file ---------------------------------------------------------------
def _upf(prefix: Path) -> Path:
    path = (
        prefix
        / gameversion.CZN_GAME_SUBDIR
        / "combinedata_manifest"
        / f"GameManifest_{gameversion.CZN_SERVICE}.upf"
    )
    path.parent.mkdir(parents=True)
    return path


def test_the_version_is_read(tmp_path):
    _upf(tmp_path).write_text(json.dumps({"local_version": 1234}), encoding="utf-8")
    assert gameversion.read_czn_version(tmp_path) == "1234"


def test_a_fifo_does_not_block(tmp_path):
    os.mkfifo(_upf(tmp_path))
    result: list[object] = []
    reader = threading.Thread(
        target=lambda: result.append(gameversion.read_czn_version(tmp_path)), daemon=True
    )
    reader.start()
    reader.join(5)
    if reader.is_alive():  # unblock the stuck reader so the test run can end
        fd = os.open(_upf_path(tmp_path), os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        reader.join(5)
        raise AssertionError("read_czn_version blocked on a FIFO")
    assert result == [None]


def _upf_path(prefix: Path) -> Path:
    return (
        prefix
        / gameversion.CZN_GAME_SUBDIR
        / "combinedata_manifest"
        / f"GameManifest_{gameversion.CZN_SERVICE}.upf"
    )


def test_a_link_is_not_followed(tmp_path):
    real = tmp_path / "real.upf"
    real.write_text(json.dumps({"local_version": 1234}), encoding="utf-8")
    _upf(tmp_path / "prefix").symlink_to(real)
    assert gameversion.read_czn_version(tmp_path / "prefix") is None


def test_a_huge_file_is_not_read_whole(tmp_path):
    body = json.dumps({"local_version": 1234, "pad": "x" * (gameversion.UPF_MAX_BYTES + 1)})
    _upf(tmp_path).write_text(body, encoding="utf-8")
    assert gameversion.read_czn_version(tmp_path) is None
