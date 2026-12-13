# SPDX-License-Identifier: GPL-3.0-or-later
"""#2355: the AppImage does not bundle libraries that every host has and that a copy would shadow.

The AppImage catalog's appdir-lint.sh warns on each file of AppImage/AppImages' excludelist found
in an AppImage. The C++ runtime is the one that broke something: a bundled copy from the build box
(Ubuntu 22.04) shadows the host's newer one, and the host's Mesa then fails to load (the sign-in
helper drops it for that reason, packaging/signin.spec). The other base libraries are on every
desktop system and ABI-stable; harfbuzz in particular must match the host's freetype, which the
entry point loads first since #669.

Deliberately kept: the GLVND loader stack (minimal distros ship none, Qt6Gui links libGL.so.1)
and fontconfig/freetype in fallback-libs/ (used only when the host has none, #669).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DROP = REPO / "scripts" / "drop_host_libs.sh"
BUILD = REPO / "scripts" / "build_appimage.sh"

HOST_ONLY = {
    "libstdc++.so.6",
    "libgcc_s.so.1",
    "libz.so.1",
    "libexpat.so.1",
    "libuuid.so.1",
    "libcom_err.so.2",
    "libgpg-error.so.0",
    "libX11.so.6",
    "libX11-xcb.so.1",
    "libharfbuzz.so.0",
    "libfribidi.so.0",
}
KEPT = {
    "libGL.so.1",
    "libEGL.so.1",
    "libGLX.so.0",
    "libOpenGL.so.0",
    "libGLdispatch.so.0",
    "fallback-libs/libfontconfig.so.1",
    "fallback-libs/libfreetype.so.6",
}


def _internal(tmp_path: Path) -> Path:
    internal = tmp_path / "_internal"
    (internal / "fallback-libs").mkdir(parents=True)
    (internal / "PyQt6" / "Qt6" / "lib").mkdir(parents=True)
    for name in HOST_ONLY | KEPT | {"libpython3.12.so.1.0", "PyQt6/Qt6/lib/libQt6Core.so.6"}:
        (internal / name).write_bytes(b"\x7fELF")
    return internal


def test_drops_the_host_libraries_and_keeps_the_rest(tmp_path):
    internal = _internal(tmp_path)
    run = subprocess.run(["bash", str(DROP), str(internal)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    left = {str(p.relative_to(internal)) for p in internal.rglob("*") if p.is_file()}
    assert left == KEPT | {"libpython3.12.so.1.0", "PyQt6/Qt6/lib/libQt6Core.so.6"}
    for name in HOST_ONLY:
        assert name in run.stdout


def test_drops_a_copy_in_a_subfolder_too(tmp_path):
    """PyInstaller may place a library next to the module that needs it."""
    internal = _internal(tmp_path)
    nested = internal / "PyQt6" / "Qt6" / "lib" / "libstdc++.so.6"
    nested.write_bytes(b"\x7fELF")
    subprocess.run(["bash", str(DROP), str(internal)], check=True, capture_output=True)
    assert not nested.exists()


def test_a_missing_library_is_fine(tmp_path):
    internal = tmp_path / "_internal"
    internal.mkdir()
    run = subprocess.run(["bash", str(DROP), str(internal)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


def test_build_runs_it_after_the_bundle_is_complete():
    text = BUILD.read_text(encoding="utf-8")
    call = text.index('bash scripts/drop_host_libs.sh "$internal"')
    assert text.rindex("copy_system_libs lib") < call
    assert text.index("fallback-libs") < call
    assert call < text.index("check_elf_hardening.py")
    assert call < text.index("build_identity.py emit")
