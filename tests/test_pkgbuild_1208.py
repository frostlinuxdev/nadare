# SPDX-License-Identifier: GPL-3.0-or-later
"""Keep the Arch recipe and the in-app rebuild instructions in step (#1208)."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _appimage_fixture import appimage_env, make_appimage

from nadare.core import selfupdate, updatecheck

ROOT = Path(__file__).resolve().parents[1]
URL = "https://github.com/frostlinuxdev/nadare"
FOLDER = Path("packaging/aur/nadare-bin")
VERSION = "1.2.3b56"
ASSET = f"Nadare-{VERSION}-x86_64.AppImage"
DIGEST = "1a" * 32


@pytest.fixture
def recipe(tmp_path):
    folder = shutil.copytree(ROOT / FOLDER, tmp_path / FOLDER)
    for filename in ("PKGBUILD", ".SRCINFO"):
        path = folder / filename
        path.write_text(re.sub(r"(pkgrel\s*=\s*)\d+", r"\g<1>8", path.read_text()))
    script = ROOT / "scripts/bump_pkgbuild.py"

    def run(sums, version=VERSION):
        assert script.is_file()
        (tmp_path / "scripts").mkdir(exist_ok=True)
        shutil.copy(script, tmp_path / "scripts")
        checksum = tmp_path / "SHA256SUMS"
        checksum.write_text(sums)
        return subprocess.run(
            [sys.executable, tmp_path / "scripts" / script.name, version, checksum],
            cwd=folder, capture_output=True, text=True, timeout=10, check=False,
        )

    return folder, run


@pytest.mark.parametrize("separator", ["  ", " *"])
def test_bump_selects_only_matching_asset_and_resets_release(recipe, separator):
    folder, run = recipe
    sums = f"{'b' * 64}  {ASSET}.zsync\n{DIGEST.upper()}{separator}{ASSET}\n"
    result = run(sums)
    assert result.returncode == 0, result.stderr
    pkg = (folder / "PKGBUILD").read_text()
    src = (folder / ".SRCINFO").read_text()
    assert f"pkgver={VERSION}\npkgrel=1\n" in pkg
    assert f"sha256sums=('{DIGEST}')" in pkg
    assert f"pkgver = {VERSION}\n\tpkgrel = 1\n" in src
    assert f"provides = nadare={VERSION}\n" in src
    assert f"noextract = {ASSET}\n" in src
    assert f"source = {ASSET}::{URL}/releases/download/v{VERSION}/{ASSET}\n" in src
    assert f"sha256sums = {DIGEST}\n" in src
    assert run(sums).returncode == 0
    assert (folder / "PKGBUILD").read_text() == pkg
    assert (folder / ".SRCINFO").read_text() == src


@pytest.mark.parametrize("case", ["missing", "invalid", "duplicate", "unsafe", "broken"])
def test_bad_inputs_leave_both_files_alone(recipe, case):
    folder, run = recipe
    pkg = folder / "PKGBUILD"
    src = folder / ".SRCINFO"
    sums = f"{DIGEST}  {ASSET}\n"
    version = VERSION
    if case == "missing":
        sums = sums.replace(ASSET, ASSET + ".zsync")
    elif case == "invalid":
        sums = sums.replace(DIGEST, "z" * 64)
    elif case == "duplicate":
        sums += sums
    elif case == "unsafe":
        version = "1.2.3$(false)"
        sums = sums.replace(VERSION, version)
    else:
        src.write_text(src.read_text().replace("sha256sums", "absent"))
    original = pkg.read_bytes(), src.read_bytes()
    result = run(sums, version)
    assert result.returncode != 0 and "Traceback" not in result.stderr
    assert (pkg.read_bytes(), src.read_bytes()) == original


def test_arch_wrapper_selects_rebuild_mode():
    pkg = (ROOT / FOLDER / "PKGBUILD").read_text()
    assert "export NADARE_MANAGED_UPDATES=pkgbuild\n" in pkg


def test_arch_allows_notices_and_blocks_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("NADARE_MANAGED_UPDATES", "pkgbuild")
    assert not updatecheck.managed_updates()
    image = make_appimage(tmp_path / "Nadare-0.1.0b22-x86_64.AppImage")
    env = appimage_env(image, NADARE_MANAGED_UPDATES="pkgbuild")
    assert selfupdate.why_not_replaceable(env) == selfupdate.MANAGED
    assert selfupdate.appimage_target(env) is None


def test_arch_update_opens_recipe_even_after_dismissal(tmp_path, qapp, monkeypatch):
    from PyQt6.QtGui import QDesktopServices
    from test_1247_update_reason import GH, _close, _shown

    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    monkeypatch.setenv("NADARE_MANAGED_UPDATES", "pkgbuild")
    monkeypatch.setattr(updatecheck, "check_latest", lambda: GH)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    window = MainWindow(Config.load(tmp_path / "config.json"))
    try:
        assert _shown(window, qapp)
        banner = window.update_banner
        assert GH.version in banner.message_label.text()
        assert "PKGBUILD" in banner.message_label.text()
        assert "makepkg -si" in banner.message_label.toolTip()
        assert "PKGBUILD" in banner.action_button.text()
        banner.action_button.click()
        window._dismiss_update()
        window.update_button.click()
        assert opened == [f"{URL}/tree/main/{FOLDER}"] * 2
        assert not window._self_update.running
    finally:
        _close(window, qapp)
