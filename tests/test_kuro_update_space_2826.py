# SPDX-License-Identifier: GPL-3.0-or-later
"""#2826: a patch update checks room for all of it before the first game file changes."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import direct
from nadare.core import directdl, diskspace, kuropatch
from nadare.core.backends import BackendError

MB = 1024 * 1024
SPARE = kuropatch.SPARE_BYTES


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _group(number: int, old: bytes, new: bytes) -> kuropatch.Group:
    name = f"Client/p{number}.pak"
    return kuropatch.Group(
        directdl.RemoteFile(f"g{number}.krpdiff", f"https://x/g{number}", MB, md5(b"p%d" % number)),
        (kuropatch.FileRef(name, md5(old), len(old)),),
        (kuropatch.FileRef(name, md5(new), len(new)),),
    )


OLD = [bytes([i]) * MB for i in range(3)]
NEW = [bytes([i + 10]) * (3 * MB) for i in range(3)]


@pytest.fixture
def update(tmp_path):
    root = tmp_path / "install"
    (root / "Client").mkdir(parents=True)
    for i, data in enumerate(OLD):
        (root / f"Client/p{i}.pak").write_bytes(data)
    patches = kuropatch.PatchPlan(
        groups=tuple(_group(i, OLD[i], NEW[i]) for i in range(3)), wholes=("Client/whole.pak",)
    )
    plan = directdl.Plan(
        game_tag="wuwa", version="4.0.0",
        files=(
            *(directdl.RemoteFile(f"Client/p{i}.pak", f"https://x/p{i}", len(NEW[i]), md5(NEW[i]))
              for i in range(3)),
            directdl.RemoteFile("Client/whole.pak", "https://x/w", 2 * MB, md5(b"w" * 2 * MB)),
        ),
        extra={kuropatch.EXTRA_KEY: {}},
    )
    return root, patches, plan


def _need(root, patches, plan, free=0, cache=None):
    return kuropatch.space_needed(patches, plan, root, free, workers=1, cache=cache)


def test_it_counts_every_groups_growth_and_the_last_staging(update):
    # Two groups grew by 2 MB each, the third needs its patch and new file beside the old one.
    assert _need(*update) == 2 * 2 * MB + MB + 3 * MB + SPARE


def test_finished_groups_are_not_counted_again(update):
    root, patches, plan = update
    for i in (0, 1, 2):
        (root / f"Client/p{i}.pak").write_bytes(NEW[i])
    assert _need(root, patches, plan) < SPARE  # only the whole file is left


def test_a_predownloaded_patch_needs_no_room(update, tmp_path):
    root, patches, plan = update
    cache = tmp_path / "cache"
    for group in patches.groups:
        path = directdl.cached_file(cache, group.patch)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" * MB)
    assert _need(root, patches, plan, cache=cache) == 2 * 2 * MB + 3 * MB + SPARE


def test_files_are_only_hashed_when_the_room_is_short(update, monkeypatch):
    root, patches, plan = update
    (root / "Client/p0.pak").write_bytes(NEW[0])
    monkeypatch.setattr(kuropatch, "_md5_of", lambda *a: pytest.fail("hashed"))
    _need(root, patches, plan, free=10 * SPARE)


@pytest.fixture
def backend(update, tmp_path, monkeypatch):
    root, patches, plan = update
    game = direct.WutheringWavesBackend(
        make_context(tmp_path, "direct-wuwa", {
            "prefix": str(tmp_path / "pfx"), "install_dir": str(root)})
    )
    write_exe(game.direct_target(), "MZ")
    game._write_version_file("3.8.0", "wuwa")
    monkeypatch.setattr(game, "_load_manifest", lambda: plan)
    monkeypatch.setattr(kuropatch, "prepare", lambda *a, **k: patches)
    return game


def _files(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (root / "Client").glob("*.pak")}


def test_too_little_room_refuses_before_anything_changes(backend, update, monkeypatch):
    root, patches, plan = update
    need = _need(root, patches, plan)
    before = _files(root)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: need - 1)
    monkeypatch.setattr(kuropatch, "apply", lambda *a, **k: pytest.fail("a patch was applied"))
    monkeypatch.setattr(directdl, "sync", lambda *a, **k: pytest.fail("the sync started"))
    with pytest.raises(BackendError, match=r"Not enough disk space on .*: need .*, .* free"):
        backend.update()
    assert _files(root) == before
    assert not backend._install_incomplete()  # the old version can still be played


def test_just_enough_room_starts_and_says_why_a_patch_was_skipped(backend, update, monkeypatch):
    root, patches, plan = update
    lines: list[str] = []
    monkeypatch.setattr(backend, "info", lambda text, **k: lines.append(text))
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: _need(root, patches, plan))

    def apply(*_a, **_k):
        return kuropatch.Outcome(
            applied=2, skipped=1, notes=["g2.krpdiff: not enough free space"]
        )

    started = []
    monkeypatch.setattr(kuropatch, "apply", apply)
    monkeypatch.setattr(directdl, "sync", lambda *a, **k: started.append(True) or {})
    backend.update()
    assert started == [True]
    assert any("g2.krpdiff: not enough free space" in line for line in lines)


def test_a_resumed_update_is_not_refused_for_the_publishers_whole_figure(
    backend, update, monkeypatch
):
    root, patches, plan = update
    for i in (0, 1, 2):
        (root / f"Client/p{i}.pak").write_bytes(NEW[i])
    backend._write_install_marker(("3.8.0", "4.0.0"))
    monkeypatch.setattr(backend, "update_space_needed", lambda: 100 * SPARE)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 10 * MB)
    started = []
    monkeypatch.setattr(kuropatch, "apply", lambda *a, **k: kuropatch.Outcome(skipped=3))
    monkeypatch.setattr(directdl, "sync", lambda *a, **k: started.append(True) or {})
    backend.update()
    assert started == [True]
