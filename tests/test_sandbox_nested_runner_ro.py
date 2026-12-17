# SPDX-License-Identifier: GPL-3.0-or-later
"""A runner kept inside the prefix or game folder stays read-only in the Sandbox.

The prefix and game folder are writable to the game. A runner inside one of them used to be
skipped as "already bound", so the game could change Proton or Wine files that run outside
the Sandbox next time. Both bwrap and flatpak-spawn mount the later read-only path over the
writable parent.
"""

from __future__ import annotations

import pytest

from nadare.core import gamesandbox
from tests.test_gamesandbox import _flags, _pairs, _wrap, layout  # noqa: F401


@pytest.mark.parametrize("parent", ["prefix", "game"])
def test_bwrap_binds_a_nested_runner_read_only_after_its_parent(layout, parent):  # noqa: F811
    base = layout["prefix"] if parent == "prefix" else layout["home"] / "Games" / "G"
    runner = base / "runners" / "GE-Proton"
    runner.mkdir(parents=True)
    kw = {"runner_dir": runner}
    if parent == "game":
        kw["install_dir"] = base
    flags = _flags(_wrap(layout, **kw)[0])
    ro = _pairs(flags, "--ro-bind")
    assert (str(runner), str(runner)) in ro
    parent_at = flags.index(str(base))
    runner_at = max(
        i for i, f in enumerate(flags) if f == "--ro-bind" and flags[i + 1] == str(runner)
    )
    assert runner_at > parent_at


def test_a_writable_folder_inside_a_bound_one_is_still_not_repeated(layout):  # noqa: F811
    inside = layout["prefix"] / "drive_c" / "Game"
    inside.mkdir(parents=True)
    binds = _pairs(_flags(_wrap(layout, install_dir=inside)[0]), "--bind")
    assert (str(inside), str(inside)) not in binds


def test_flatpak_exposes_a_nested_runner_read_only(layout, tmp_path):  # noqa: F811
    runner = layout["prefix"] / "runners" / "GE-Proton"
    runner.mkdir(parents=True)
    env_dir = tmp_path / "envdir"
    env_dir.mkdir()
    cmd, _env = gamesandbox.wrap_flatpak(
        ["game.exe"],
        layout["env"],
        prefix=layout["prefix"],
        install_dir=layout["prefix"] / "drive_c" / "Game",
        runner_dir=runner,
        home=layout["home"],
        env_dir=env_dir,
    )
    assert f"--sandbox-expose-path-ro={runner.resolve()}" in cmd
