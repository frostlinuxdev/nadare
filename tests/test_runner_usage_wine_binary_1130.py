# SPDX-License-Identifier: GPL-3.0-or-later
"""A custom ``wine_binary`` inside a runner keeps that runner in use (audit 11-30, P05 F1).

``runner_usage`` read only the runner setting. A profile that points ``wine_binary`` at
``…/<runner>/files/bin/wine`` left that runner listed as unused: the Runners dialog offered it for
deletion ("No game uses them") and the next launch failed on the missing binary.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core import runners


@pytest.fixture
def root(tmp_path, monkeypatch):
    folder = tmp_path / "runners"
    folder.mkdir()
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: folder)
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    monkeypatch.setattr(runners, "is_recommended", lambda key: False)
    return folder


def _make(root: Path, name: str) -> Path:
    d = root / name
    (d / "files" / "bin").mkdir(parents=True)
    (d / "proton").write_text("#!/bin/sh\n")
    (d / "files" / "bin" / "wine").write_text("#!/bin/sh\n")
    return d


@pytest.mark.parametrize("where", ["top", "extra"])
def test_a_wine_binary_inside_a_runner_uses_that_runner(root, where):
    used = _make(root, "dwproton-11.0-15")
    other = _make(root, "dwproton-10.0-3")
    wine = str(used / "files" / "bin" / "wine")
    profile = {"backend": "wine", "wine_binary": wine}
    if where == "extra":
        profile = {"backend": "wine", "extra": {"wine_binary": wine}}
    profiles = {"g": profile}
    usage = runners.runner_usage(profiles)
    assert usage[str(used)] == ["g"]
    assert usage[str(other)] == []
    assert used not in runners.unused_old_runners(profiles)


def test_a_wine_binary_through_a_symlinked_runner_counts(root, tmp_path):
    real = _make(root, "GE-Proton10-4")
    link = tmp_path / "elsewhere"
    link.symlink_to(real)
    wine = str(link / "files" / "bin" / "wine")
    usage = runners.runner_usage({"g": {"backend": "wine", "wine_binary": wine}})
    assert usage[str(real)] == ["g"]


def test_a_wine_binary_outside_the_runners_marks_nothing(root):
    kept = _make(root, "GE-Proton10-4")
    usage = runners.runner_usage({"g": {"backend": "lutris", "wine_binary": "/usr/bin/wine"}})
    assert usage[str(kept)] == []
