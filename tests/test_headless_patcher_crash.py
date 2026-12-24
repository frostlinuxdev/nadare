# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A windowless patcher release that crashes at start gives way to the release before it."""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core import externalops
from nadare.core import externalpatch as ep
from nadare.core.backends import BackendError
from tests.test_azur_translations_2054 import BOOT, POOL, TORI, Game, HeadlessBackend


class Rig(HeadlessBackend):
    """Each cached exe's folder names its release; ``broken`` ones end at once, without a log."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, Game(root))
        self.broken: dict[str, str] = {}  # tag -> the action it dies on ("" = any)

    def run_in_prefix(self, args, cwd, *, sandbox=False, read_only=()):
        tag = Path(args[0]).parent.name
        action = args[args.index("--cli") + 1]
        dies_on = self.broken.get(tag)
        if dies_on is not None and dies_on in ("", action):
            self.ran.append(args)
            return 101
        return super().run_in_prefix(args, cwd, sandbox=sandbox, read_only=read_only)

    def tags(self) -> list[str]:
        return [Path(args[0]).parent.name for args in self.ran]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(externalops.paths, "cache_dir", lambda: tmp_path / "cache")
    root = tmp_path / "game"
    root.mkdir()
    (root / ".nadare-version.json").write_text('{"version": "1.0.2"}')
    return Rig(root)


def _press(rig, *tags: str):
    def fetch_exe(tool, release, cache_dir, **_how):
        path = Path(cache_dir) / release.tag / tool.exe_asset
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"MZ " + release.tag.encode())
        return path

    releases = [
        ep.Release(tag=t, exe_url="https://github.com/a", sums_url="", sha256="ab" * 32)
        for t in tags
    ]
    return externalops.run(
        rig, TORI.id, consent=True, fetch_releases=lambda _t: releases, fetch_exe=fetch_exe
    )


@pytest.mark.parametrize("dies_on", ["", "install"])
def test_the_next_press_uses_the_release_before(rig, dies_on):
    rig.broken = {"v3": dies_on}
    with pytest.raises(BackendError, match="v?3 crashed at start.*Press again"):
        _press(rig, "v3", "v2", "v1")
    record = _press(rig, "v3", "v2", "v1")
    assert record is not None and record.tag == "v2"
    assert (rig.root / POOL).read_bytes() == (rig.root / BOOT).read_bytes() == b"en"


@pytest.mark.parametrize("dies_on", ["", "install"])
def test_two_broken_releases_in_a_row_reach_the_third(rig, dies_on):
    rig.broken = {"v3": dies_on, "v2": dies_on}
    for _press_no in range(2):
        with pytest.raises(BackendError, match="crashed at start"):
            _press(rig, "v3", "v2", "v1")
    record = _press(rig, "v3", "v2", "v1")
    assert record is not None and record.tag == "v1"


def test_a_new_release_is_tried_again_after_broken_ones(rig):
    rig.broken = {"v3": "", "v2": ""}
    for _press_no in range(2):
        with pytest.raises(BackendError):
            _press(rig, "v3", "v2", "v1")
    assert _press(rig, "v4", "v3", "v2", "v1").tag == "v4"


def test_a_status_that_says_why_is_not_a_crash(rig):
    rig.game.error = "The game folder cannot be read."
    with pytest.raises(BackendError, match="cannot be read"):
        _press(rig, "v3", "v2")
    assert not ep.load_history(TORI, externalops._cache(TORI)).bad


def test_a_status_that_fails_late_is_not_a_crash_at_start(rig, monkeypatch):
    rig.broken = {"v3": ""}
    monkeypatch.setattr(ep, "CRASH_AT_START_SECONDS", -1.0)
    with pytest.raises(BackendError, match="stopped with code 101"):
        _press(rig, "v3", "v2")
    assert not ep.load_history(TORI, externalops._cache(TORI)).bad


def test_a_release_that_worked_here_blames_the_setup(rig):
    _press(rig, "v3", "v2")
    for rel in (POOL, BOOT):
        (rig.root / rel).write_bytes(b"jp")
    rig.broken = {"v3": ""}
    with pytest.raises(BackendError, match="started here before"):
        _press(rig, "v3", "v2")
    assert not ep.load_history(TORI, externalops._cache(TORI)).bad
