# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""NixOS keeps programs and Vulkan drivers outside the FHS paths (#2262)."""

from __future__ import annotations

import os

import pytest

from nadare.core import gamesandbox, graphics, process, userns


def _dirs(search_path: str) -> list[str]:
    return search_path.split(os.pathsep)


def test_vulkaninfo_search_includes_the_nixos_system_profile() -> None:
    dirs = _dirs(graphics._vulkaninfo_search_path({}))
    assert "/run/current-system/sw/bin" in dirs
    assert "/usr/bin" in dirs


def test_vulkaninfo_search_includes_the_nixos_per_user_profile(monkeypatch) -> None:
    monkeypatch.setattr(graphics, "_user_name", lambda: "kim")
    assert "/etc/profiles/per-user/kim/bin" in _dirs(graphics._vulkaninfo_search_path({}))


def test_vulkaninfo_search_trusts_nix_store_entries_on_path() -> None:
    store = "/nix/store/0abc-vulkan-tools-1.4/bin"
    dirs = _dirs(graphics._vulkaninfo_search_path({"PATH": f"{store}:/home/kim/bin:."}))
    assert store in dirs
    # Other PATH entries stay untrusted: a dropped vulkaninfo there must not run (L10).
    assert "/home/kim/bin" not in dirs
    assert "." not in dirs


@pytest.mark.parametrize(
    "entry",
    ["/nix/store/../../home/kim/bin", "nix/store/x/bin", "/nix/storefake/bin", "/nix/store"],
)
def test_vulkaninfo_search_rejects_lookalike_store_entries(entry: str) -> None:
    assert entry not in _dirs(graphics._vulkaninfo_search_path({"PATH": entry}))


def test_vulkaninfo_is_found_in_the_nixos_profile(tmp_path, monkeypatch) -> None:
    tool = tmp_path / "vulkaninfo"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setattr(graphics, "_vulkaninfo_search_path", lambda environ=None: str(tmp_path))
    assert graphics._vulkaninfo_path() == str(tool)


def test_icd_dirs_include_the_nixos_driver_links() -> None:
    assert "/run/opengl-driver/share/vulkan/icd.d" in graphics._ICD_DIRS
    assert "/run/opengl-driver-32/share/vulkan/icd.d" in graphics._ICD_DIRS


def test_true_binary_prefers_bin_true() -> None:
    assert process.true_binary(exists=lambda p: True) == "/bin/true"


def test_true_binary_falls_back_to_the_nixos_profile() -> None:
    found = process.true_binary(exists=lambda p: p == "/run/current-system/sw/bin/true")
    assert found == "/run/current-system/sw/bin/true"


def test_true_binary_without_any_copy_keeps_bin_true() -> None:
    assert process.true_binary(exists=lambda p: False) == "/bin/true"


def test_sandbox_check_runs_the_true_that_exists(monkeypatch) -> None:
    seen: list[list[str]] = []

    class Done:
        returncode = 0
        stderr = ""

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return Done()

    monkeypatch.setattr(
        process, "true_binary", lambda exists=None: "/run/current-system/sw/bin/true"
    )
    monkeypatch.setattr(gamesandbox.subprocess, "run", fake_run)
    assert gamesandbox.works("/fake/bwrap") == (True, "")
    assert seen[0][-1] == "/run/current-system/sw/bin/true"


def test_userns_probe_runs_the_true_that_exists(monkeypatch) -> None:
    seen: list[list[str]] = []

    class Done:
        returncode = 0
        stderr = ""
        stdout = ""

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return Done()

    monkeypatch.setattr(
        process, "true_binary", lambda exists=None: "/run/current-system/sw/bin/true"
    )
    monkeypatch.setattr(userns, "permitted_runtime_copies", lambda copies: ["/fake/srt-bwrap"])
    monkeypatch.setattr(gamesandbox, "recorded_runtime_copies", lambda: [])
    assert userns.probe(run=fake_run) is True
    assert seen[0][-1] == "/run/current-system/sw/bin/true"
