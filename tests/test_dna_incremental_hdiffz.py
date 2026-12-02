# SPDX-License-Identifier: GPL-3.0-or-later
"""Duet Night Abyss incremental updates against diffs made by the reference HDiffPatch tool (#2064).

The fixtures were made with upstream ``hdiffz -SD -c-zstd -C-fadler64`` (the format of the
live DNA patches) from the trees ``_make_trees`` builds, so these tests do not depend on the
test-side encoder in ``test_dna_incremental.py``:

    hdiffz -SD -c-zstd -C-fadler64 old new hdiffz_dir_delta.hdiff
    hdiffz -SD -c-zstd -C-fadler64 <empty folder> old hdiffz_dir_full_old.hdiff
"""

from __future__ import annotations

import hashlib
import random
from pathlib import Path

from _httpserver import Server

from nadare.core import directdl as dd
from nadare.core import hdiffsf

FIX = Path(__file__).parent / "fixtures" / "hdiff"


def _make_trees(root: Path) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Old and new client trees: changed, unchanged, moved, added and dropped files."""
    r = random.Random(1970)
    base = r.randbytes(12000)
    big = r.randbytes(40000)
    old = {
        "EM.exe": base,
        "EM/Content/data.pak": big,
        "Engine/same.dll": b"S" * 5000,
        "Engine/moved.dll": b"M" * 4000,
        "EM/gone.txt": b"bye" * 100,
        "empty.bin": b"",
    }
    exe = bytearray(base)
    exe[1000:1010] = b"X" * 10
    exe += b"tail" * 50
    pak = bytearray(big)
    pak[5000:5100] = bytes(100)
    pak = pak[:30000] + r.randbytes(3000) + pak[30000:]
    new = {
        "EM.exe": bytes(exe),
        "EM/Content/data.pak": bytes(pak),
        "Engine/same.dll": b"S" * 5000,
        "EM/Binaries/moved.dll": b"M" * 4000,
        "EM/new.cfg": b"cfg=1\n",
        "empty.bin": b"",
    }
    for name, files in (("old", old), ("new", new)):
        for rel, data in files.items():
            path = root / name / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return old, new


def _files(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not p.relative_to(root).parts[0].startswith(".nadare")
    }


def test_apply_dir_matches_reference_tool_output(tmp_path):
    _old, new = _make_trees(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    members = hdiffsf.apply_dir(FIX / "hdiffz_dir_delta.hdiff", tmp_path / "old", out)
    assert sorted(members) == sorted(new)
    assert _files(out) == new


def _archive(name: str, url: str, data: bytes, unwrap: tuple[str, ...], size: int) -> dd.Archive:
    return dd.Archive(
        name,
        dd.RemoteFile(name, url, len(data), md5=hashlib.md5(data).hexdigest()),  # noqa: S324
        unwrap=unwrap,
        slot="client",
        installed_size=size,
    )


def test_full_install_then_delta_update_leaves_exactly_the_new_tree(tmp_path):
    old, new = _make_trees(tmp_path)
    full = (FIX / "hdiffz_dir_full_old.hdiff").read_bytes()
    delta = (FIX / "hdiffz_dir_delta.hdiff").read_bytes()
    dest = tmp_path / "game"
    s = Server({"/full.hdiff": full, "/delta.hdiff": delta})
    try:
        first = dd.Plan(
            "dna",
            "1.7 (17002)",
            archives=(
                _archive(
                    "full_17002.hdiff",
                    s.url + "/full.hdiff",
                    full,
                    ("hdiff",),
                    sum(map(len, old.values())),
                ),
            ),
            exe="EM.exe",
        )
        dd.sync(first, dest)
        assert _files(dest) == old

        update = dd.Plan(
            "dna",
            "1.8 (18001)",
            archives=(
                _archive(
                    "v17002_to_v18001.hdiff",
                    s.url + "/delta.hdiff",
                    delta,
                    ("hdiff-delta",),
                    sum(map(len, new.values())),
                ),
            ),
            exe="EM.exe",
        )
        dd.sync(update, dest)
        # Changed, moved and added files are the new build's; the dropped file and the
        # moved file's old path are gone (slot "client" supersedes the full install).
        assert _files(dest) == new
        assert not (dest / dd.DL_DIR).exists()
    finally:
        s.close()
