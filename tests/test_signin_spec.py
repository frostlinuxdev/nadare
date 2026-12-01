# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""What packaging/signin.spec keeps out of the sign-in helper's bundle."""

import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "packaging" / "signin.spec"
BUILD = ROOT / "scripts" / "build_signin_helper.sh"


def _wanted():
    """The spec's filter, run without PyInstaller: its constants and ``_wanted`` only."""
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    keep = [
        node
        for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name == "_wanted")
        or (
            isinstance(node, ast.Assign)
            and all(isinstance(t, ast.Name) and t.id.startswith("_") for t in node.targets)
        )
    ]
    space: dict = {"os": os}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(SPEC), "exec"), space)  # noqa: S102
    return space["_wanted"]


def _entry(dest: str) -> tuple[str, str, str]:
    return (dest, "/somewhere/" + dest.rsplit("/", 1)[-1], "BINARY")


def test_the_c_plus_plus_runtime_comes_from_the_system() -> None:
    # A bundled libstdc++ older than the system's shadows it, and the system's graphics
    # drivers (Mesa) then fail to load: no EGL, and the window aborts (KDE rig, 11-30).
    wanted = _wanted()
    for name in ("libstdc++.so.6", "libgcc_s.so.1"):
        assert not wanted(_entry(name)), name


def test_the_rest_of_the_bundle_stays() -> None:
    wanted = _wanted()
    for dest in (
        "libnss3.so",
        "libpython3.12.so.1.0",
        "PyQt6/Qt6/lib/libQt6WebEngineCore.so.6",
        "PyQt6/Qt6/translations/qtwebengine_locales/en-US.pak",
    ):
        assert wanted(_entry(dest)), dest
    assert not wanted(_entry("PyQt6/Qt6/plugins/platformthemes/libqgtk3.so"))


def test_the_build_refuses_a_bundle_with_the_c_plus_plus_runtime() -> None:
    script = BUILD.read_text(encoding="utf-8")
    assert "libstdc++.so" in script and "libgcc_s.so" in script
