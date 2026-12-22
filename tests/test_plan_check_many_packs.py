# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Checking a plan with thousands of packs is quick: Cancel cannot land before it ends."""

from __future__ import annotations

import random

import pytest

from nadare.core import directdl


def _plan(paths):
    return directdl.Plan(
        game_tag="many",
        version="1",
        files=(),
        archives=tuple(
            directdl.Archive(
                name=f"pack-{index}",
                source=directdl.RemoteFile(path=path, url="https://cdn.example/p", size=1),
                unwrap=("zip",),
            )
            for index, path in enumerate(paths)
        ),
    )


def _outcome(call):
    try:
        call()
    except directdl.DirectError as exc:
        return str(exc)
    return None


def _every_pair(paths):
    for index, path in enumerate(paths):
        for other in paths[:index]:
            directdl._check_cache_path_clash(path, other)


def test_unrelated_packs_are_not_compared_with_each_other(monkeypatch):
    calls = []
    monkeypatch.setattr(directdl, "_check_cache_path_clash", lambda a, b: calls.append((a, b)))
    directdl._validate_plan(_plan([f"data/{n:05}.bundle.zip" for n in range(3000)]))
    assert len(calls) < 3000


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize(
    "suffix",
    [
        ".part", ".part-3", ".part-3.done", ".part.ranges.json", ".nadare-new", ".nadare-gz",
        ".nadare-new.part", ".nadare-gz.part-1", "/inner.zip", ".part/inner.zip",
        ".nadare-new/inner.zip",
    ],
)
def test_a_clash_is_found_among_many_packs(suffix, swap):
    pair = ["d/a.zip", "d/a.zip" + suffix]
    if swap:
        pair.reverse()
    paths = [f"d/{n}.zip" for n in range(50)]
    paths[10:10] = pair[:1]
    paths.append(pair[1])
    assert _outcome(lambda: directdl._validate_plan(_plan(paths))) is not None


def test_same_answer_as_comparing_every_pair():
    rng = random.Random(2570)
    tails = [
        "", ".zip", ".part", ".part-1", ".part.x", ".nadare-new", ".nadare-gz", "/b", ".partial",
    ]
    clashes = 0
    for _ in range(4000):
        paths = list(
            dict.fromkeys(
                rng.choice("abc") + rng.choice(tails) + rng.choice(tails)
                for _ in range(rng.randint(2, 6))
            )
        )
        expected = _outcome(lambda paths=paths: _every_pair(paths))
        plan = _plan(paths)
        assert _outcome(lambda plan=plan: directdl._validate_plan(plan)) == expected, paths
        clashes += expected is not None
    assert 200 < clashes < 3800  # both answers were really tried
