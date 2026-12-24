# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""MangoHud is found in every shared data folder the Vulkan loader reads."""

from pathlib import Path

import pytest

from nadare.core import graphics, mangohud


def _install(share: Path) -> Path:
    layers = share / "vulkan" / "implicit_layer.d"
    layers.mkdir(parents=True)
    manifest = layers / "MangoHud.x86_64.json"
    manifest.write_text(
        '{"layer":{"name":"VK_LAYER_MANGOHUD_overlay_x86_64",'
        '"enable_environment":{"MANGOHUD":"1"},'
        '"disable_environment":{"DISABLE_MANGOHUD":"1"}}}'
    )
    return manifest


def test_xdg_data_dirs_are_searched(tmp_path: Path) -> None:
    manifest = _install(tmp_path / "system" / "share")
    environ = {
        "HOME": str(tmp_path / "home"),
        "XDG_DATA_DIRS": f"relative/share::{tmp_path / 'system' / 'share'}",
    }
    roots = mangohud.default_layer_roots(environ)
    assert manifest.parent in roots
    assert all(root.is_absolute() for root in roots)


@pytest.mark.parametrize("value", [None, ""])
def test_the_usual_folders_when_unset_or_empty(tmp_path: Path, value: str | None) -> None:
    environ = {"HOME": str(tmp_path)}
    if value is not None:
        environ["XDG_DATA_DIRS"] = value
    roots = mangohud.default_layer_roots(environ)
    assert Path("/usr/local/share/vulkan/implicit_layer.d") in roots
    assert Path("/usr/share/vulkan/implicit_layer.d") in roots
    assert len(roots) == len(set(roots))


def test_the_system_folder_counts_when_data_dirs_leaves_it_out(tmp_path: Path) -> None:
    environ = {"HOME": str(tmp_path), "XDG_DATA_DIRS": str(tmp_path / "other")}
    assert Path("/usr/share/vulkan/implicit_layer.d") in mangohud.default_layer_roots(environ)


def test_the_launch_and_the_report_agree(tmp_path: Path) -> None:
    manifest = _install(tmp_path / "share")
    environ = {
        "HOME": str(tmp_path / "home"),
        "XDG_DATA_DIRS": str(tmp_path / "share"),
        "MANGOHUD": "1",
    }
    assert str(manifest) in graphics.implicit_layer_summary(environ)
    assert manifest.parent in mangohud.default_layer_roots(environ)
