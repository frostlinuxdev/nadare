# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A new copy of a runner never replaces the one that a running game uses.

Repairing a runner puts a fresh copy in the same folder and deletes the old one. A game that
was running on it lost the files it had not loaded yet.
"""

from __future__ import annotations

import tarfile

import pytest
from runner_layout import make_runner

from nadare.core import paths, process, runner_failures, runners, runneruse

TAG = "dwproton-11.0-20"


@pytest.fixture(autouse=True)
def _no_visible_processes(monkeypatch):
    # Another Flatpak window: only the lock tells that its game runs.
    monkeypatch.setattr(process.ProcessScanRound, "records", lambda self: ())


def _archive(tmp_path, name, content):
    folder = tmp_path / content / name
    folder.mkdir(parents=True)
    (folder / "proton").write_text("#!/bin/sh\n")
    (folder / "version").write_text(content)
    path = tmp_path / f"{content}.tar"
    with tarfile.open(path, "w") as archive:
        archive.add(folder, arcname=name)
    return path


def test_a_runner_in_use_is_not_replaced(tmp_path):
    root = paths.runners_dir()
    runners._extract(_archive(tmp_path, "GE-X", "old"), cancel=None, emit=lambda _e: None)
    new = _archive(tmp_path, "GE-X", "new")
    with runneruse.hold([], {"PROTONPATH": str(root / "GE-X")}):
        with pytest.raises(runners.RunnerError, match="is using"):
            runners._extract(new, cancel=None, emit=lambda _e: None)
        assert (root / "GE-X" / "version").read_text() == "old"
    assert [entry.name for entry in root.iterdir()] == ["GE-X"]
    runners._extract(new, cancel=None, emit=lambda _e: None)
    assert (root / "GE-X" / "version").read_text() == "new"


@pytest.mark.parametrize("why", ["asked", "damaged"])
def test_a_repair_waits_until_the_other_game_is_closed(monkeypatch, why):
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    paths.runners_dir().mkdir(parents=True, exist_ok=True)
    tree = make_runner(paths.runners_dir() / f"{TAG}-x86_64", version=f"1794581887 {TAG}")
    downloads: list[bool] = []

    def install(runner_id, **options):
        downloads.append(options.get("force", False))
        return tree

    monkeypatch.setattr(runners, "install", install)
    if why == "asked":
        runner_failures.request_reinstall(TAG)
    else:
        runner_failures.record_result("g", TAG, "failure", wine_crash=True)
        monkeypatch.setattr(runners, "verify_runner", lambda *a, **kw: ["files/bin/wine"])
    said: list[str] = []
    with runneruse.hold([], {"PROTONPATH": str(tree)}):
        found = runners.ensure_pinned("dwproton", emit=lambda e: said.append(e.message))
    assert found == tree
    assert downloads == []
    assert any("another game" in text for text in said)
    # The repair is still due, and runs at the next start.
    assert runners.ensure_pinned("dwproton") == tree
    assert downloads == [True]


@pytest.mark.parametrize("why", ["asked", "damaged"])
def test_czn_waits_with_its_repair_too(tmp_path, monkeypatch, why):
    from _backend_helpers import make_context

    from nadare.backends.czn.backend import CznBackend

    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    paths.runners_dir().mkdir(parents=True, exist_ok=True)
    tree = make_runner(paths.runners_dir() / f"{TAG}-x86_64", version=f"1794581887 {TAG}")
    downloads: list[bool] = []

    def install(runner_id, **options):
        downloads.append(options.get("force", False))
        return tree

    monkeypatch.setattr(runners, "install", install)
    if why == "asked":
        runner_failures.request_reinstall(TAG)
    else:
        runner_failures.record_result("g", TAG, "failure", wine_crash=True)
        monkeypatch.setattr(runners, "verify_runner", lambda *a, **kw: ["files/bin/wine"])
    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    with runneruse.hold([], {"PROTONPATH": str(tree)}):
        assert backend._pinned_runner("dwproton") == tree
    assert downloads == []
    assert backend._pinned_runner("dwproton") == tree
    assert downloads == [True]
