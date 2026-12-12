# SPDX-License-Identifier: GPL-3.0-or-later
"""#2352: the AppImage passes the checks app catalogs and software centres run on it.

``desktop-file-validate`` must say nothing at all (not even a hint), ``appstreamcli
validate-tree`` must pass, and the metainfo's launchable must name the desktop file the image
really ships. The AppImage catalog (AppImage/appimage.github.io) runs these on every listed
AppImage; b33 shipped ``nadare.desktop`` while the metainfo named
``io.github.frostlinuxdev.Nadare.desktop``, and listed two main categories.
"""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
STAGE = REPO / "scripts" / "stage_appimage_metadata.sh"
APP_ID = "io.github.frostlinuxdev.Nadare"


def _stage(tmp_path: Path) -> Path:
    appdir = tmp_path / "AppDir"
    env = {**os.environ, "PYTHON": sys.executable, "QT_QPA_PLATFORM": "offscreen"}
    subprocess.run(["bash", str(STAGE), str(appdir)], cwd=REPO, check=True, env=env)
    return appdir


def _png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a PNG"
    return struct.unpack(">II", data[16:24])


def test_the_desktop_entry_is_a_game_only():
    text = (REPO / "packaging" / "nadare.desktop").read_text(encoding="utf-8")
    assert re.search(r"^Categories=Game;$", text, re.M)


def test_the_appimage_ships_the_desktop_file_its_metainfo_names(tmp_path):
    appdir = _stage(tmp_path)
    root_entries = sorted(p.name for p in appdir.glob("*.desktop"))
    assert root_entries == [f"{APP_ID}.desktop"]
    assert (appdir / "usr/share/applications" / f"{APP_ID}.desktop").is_file()
    assert not (appdir / "usr/share/applications" / "nadare.desktop").exists()
    metainfo = (appdir / "usr/share/metainfo" / f"{APP_ID}.appdata.xml").read_text()
    launchables = re.findall(r'<launchable type="desktop-id">([^<]+)</launchable>', metainfo)
    assert launchables == [f"{APP_ID}.desktop"]
    # The icon the desktop file names is at the AppDir root (appimagetool) and in hicolor.
    assert (appdir / "nadare.png").is_file()
    assert (appdir / "usr/share/icons/hicolor/scalable/apps/nadare.svg").is_file()


def test_the_metainfo_has_the_name_the_catalog_lint_finds(tmp_path):
    """#2355: the AppImage catalog's appdir-lint.sh only looks for usr/share/metainfo/*appdata.xml.

    One file only: two copies of the same component would be a duplicate for appstreamcli.
    """
    appdir = _stage(tmp_path)
    names = sorted(p.name for p in (appdir / "usr/share/metainfo").iterdir())
    assert names == [f"{APP_ID}.appdata.xml"]
    source = REPO / "packaging" / "flatpak" / f"{APP_ID}.metainfo.xml"
    assert (appdir / "usr/share/metainfo" / names[0]).read_bytes() == source.read_bytes()


def test_the_diricon_is_a_256_png(tmp_path):
    """#2355: the catalog uses .DirIcon as the thumbnail and warns unless it is a PNG."""
    appdir = _stage(tmp_path)
    diricon = appdir / ".DirIcon"
    assert diricon.is_symlink() and os.readlink(diricon) == "nadare.png"
    assert _png_size(diricon) == (256, 256)
    assert _png_size(appdir / "usr/share/icons/hicolor/256x256/apps/nadare.png") == (256, 256)
    # Only one icon named nadare at the root, so appimagetool cannot pick the SVG instead.
    assert not (appdir / "nadare.svg").exists()


def test_the_rendered_icon_is_not_blank(tmp_path):
    appdir = _stage(tmp_path)
    from PyQt6.QtGui import QImage

    image = QImage(str(appdir / "nadare.png"))
    assert not image.isNull()
    opaque = sum(
        1 for y in range(0, 256, 8) for x in range(0, 256, 8) if image.pixelColor(x, y).alpha() > 0
    )
    assert opaque > 100


def test_the_window_still_matches_the_entry(tmp_path):
    """Docks match the window by StartupWMClass; the window's WM_CLASS stays ``nadare``."""
    appdir = _stage(tmp_path)
    text = (appdir / f"{APP_ID}.desktop").read_text()
    assert re.search(r"^StartupWMClass=nadare$", text, re.M)
    assert re.search(r"^Icon=nadare$", text, re.M)


def test_build_appimage_uses_the_staging_script():
    text = (REPO / "scripts" / "build_appimage.sh").read_text(encoding="utf-8")
    assert "scripts/stage_appimage_metadata.sh AppDir" in text
    # The icon is rendered with the build interpreter (PyQt6's QtSvg), not whatever python3 is.
    assert 'PYTHON="$PY" bash scripts/stage_appimage_metadata.sh AppDir' in text
    assert "AppDir/nadare.desktop" not in text


@pytest.mark.skipif(
    shutil.which("desktop-file-validate") is None, reason="desktop-file-validate is not installed"
)
def test_desktop_file_validate_says_nothing(tmp_path):
    appdir = _stage(tmp_path)
    for entry in [*appdir.glob("*.desktop"), *appdir.glob("usr/share/applications/*.desktop")]:
        run = subprocess.run(["desktop-file-validate", str(entry)], capture_output=True, text=True)
        assert run.returncode == 0 and (run.stdout + run.stderr).strip() == "", run.stdout


@pytest.mark.skipif(shutil.which("appstreamcli") is None, reason="appstreamcli is not installed")
def test_appstream_validate_tree_passes(tmp_path):
    appdir = _stage(tmp_path)
    run = subprocess.run(
        ["appstreamcli", "validate-tree", "--no-net", str(appdir)], capture_output=True, text=True
    )
    assert run.returncode == 0, run.stdout + run.stderr
