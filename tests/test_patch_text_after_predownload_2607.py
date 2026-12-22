# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The patch step names what is left to download after a predownload (#2607)."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends.direct_wuwa import WutheringWavesBackend
from nadare.core import directdl as dd
from nadare.core import kuropatch
from nadare.core.diskspace import human_size

MIB = 2**20


def _patches() -> kuropatch.PatchPlan:
    return kuropatch.PatchPlan(groups=tuple(
        kuropatch.Group(dd.RemoteFile(path=f"{i}.krpdiff", url="https://x.example/p",
                                      size=size, md5=str(i) * 32), (), ())
        for i, size in ((1, 3 * MIB), (2, 1 * MIB))
    ))


def _hold(cache, digit: int, size: int) -> None:
    folder = cache / "files"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (str(digit) * 32)).open("wb") as fh:
        fh.truncate(size)


@pytest.mark.parametrize(("held", "text", "left"), [
    ({}, "({} to download)", 4),
    ({1: 3 * MIB}, "({} to download, the rest is predownloaded)", 1),
    ({1: 3 * MIB, 2: 1 * MIB}, "(already predownloaded)", 0),
    ({1: 2 * MIB}, "({} to download)", 4),  # a cut-off file is fetched again
])
def test_the_step_counts_the_predownload(tmp_path, monkeypatch, held, text, left):
    cache = tmp_path / "cache"
    for digit, size in held.items():
        _hold(cache, digit, size)
    backend = WutheringWavesBackend(make_context(tmp_path, "direct-wuwa", {}))
    events = []
    backend.ctx.emit = events.append
    backend._background_patches = _patches()
    backend._patch_numbers = {}
    monkeypatch.setattr(kuropatch, "apply", lambda *a, **k: kuropatch.Outcome())
    plan = dd.Plan(game_tag="wuwa", version="4.0.0", extra={kuropatch.EXTRA_KEY: {}})
    backend._apply_update_patches(plan, "3.8.0", None, cache)
    steps = [e.message for e in events if e.kind == "step"]
    assert len(steps) == 1 and steps[0].endswith(text.format(human_size(left * MIB))), steps
