# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Hostile and unlucky launcher payloads and prefixes (#1979).

``ensure_launcher`` decides whether a payload is a launcher and copies it into the
prefix. Once ``Launcher.exe`` is there, every later Play trusts it and never unpacks
again, so a payload accepted but not really installed, or a stale entry that blocks the
copy, leaves the user unable to start the game until they delete files by hand.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nadare.core import silverpalace_launcher as spl
from nadare.core.events import Cancelled

APP = "SilverPalaceLauncherGlobal.exe"
VERSIONED = "1.2.8.2345"


@pytest.fixture
def prefix(tmp_path):
    root = tmp_path / "prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return root


def _payload(out: Path) -> None:
    (out / VERSIONED).mkdir(parents=True)
    (out / VERSIONED / APP).write_bytes(b"app")
    (out / "Launcher.exe").write_bytes(b"stub")


def _ensure(prefix, tmp_path, payload=_payload, **kw):
    """Run ensure_launcher with fakes; returns (exe, downloads)."""
    downloads = []

    def download(url, dest):
        downloads.append(url)
        Path(dest).write_bytes(b"installer")

    def run(argv, **_kw):
        out = Path(next(a for a in argv if a.startswith("-o"))[2:])
        payload(out)

        class R:
            returncode = 0
            stderr = ""

        return R()

    kw.setdefault("download", download)
    kw.setdefault("which", lambda name: "/usr/bin/7z")
    kw.setdefault("pin_check", lambda path: None)
    kw.setdefault("pin_require", lambda url: None)
    kw.setdefault("resolve_url", lambda: "https://cdn.elementagames.com/a.exe")
    kw.setdefault("run", run)
    exe = spl.ensure_launcher(prefix, data_dir=tmp_path / "data", **kw)
    return exe, downloads


# ------------------------------------------------- the payload is not a launcher
def test_an_installer_whose_app_is_a_folder_is_refused(prefix, tmp_path):
    # The check only asks whether something with that name is there, and a folder is
    # enough. The copy then installs an empty folder, Launcher.exe exists, and every
    # later Play returns a launcher whose program is missing.
    def broken(out: Path) -> None:
        (out / "Launcher.exe").write_bytes(b"stub")
        (out / VERSIONED / APP).mkdir(parents=True)

    with pytest.raises(spl.SilverPalaceLauncherError):
        _ensure(prefix, tmp_path, payload=broken)
    assert not spl.launcher_path(prefix).exists()


def test_an_installer_whose_app_is_a_link_is_refused(prefix, tmp_path):
    # The copy layer refuses links, so this payload installs a versioned folder with no
    # program in it; the check said it was fine because it only asks glob.
    def linked(out: Path) -> None:
        (out / "Launcher.exe").write_bytes(b"stub")
        (out / VERSIONED).mkdir(parents=True)
        (out / "real.bin").write_bytes(b"app")
        (out / VERSIONED / APP).symlink_to(out / "real.bin")

    with pytest.raises(spl.SilverPalaceLauncherError):
        _ensure(prefix, tmp_path, payload=linked)
    assert not spl.launcher_path(prefix).exists()


def test_the_payloads_launcher_exe_must_be_a_plain_file(prefix, tmp_path):
    # Every other payload entry has its links refused; Launcher.exe is copied with
    # copy2, which follows a link and copies whatever local file it names (for example
    # Nadare's own environment) into the prefix.
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"private")

    def linked(out: Path) -> None:
        (out / VERSIONED).mkdir(parents=True)
        (out / VERSIONED / APP).write_bytes(b"app")
        (out / "Launcher.exe").symlink_to(outside)

    with pytest.raises(spl.SilverPalaceLauncherError):
        _ensure(prefix, tmp_path, payload=linked)
    exe = spl.launcher_path(prefix)
    assert not (exe.exists() and exe.read_bytes() == b"private")


# --------------------------------------- stale entries must not block the install


# ------------------------------------------------------------------ held cases
def test_an_existing_launcher_exe_that_is_a_link_is_replaced(prefix, tmp_path):  # held
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"private")
    spl.launcher_dir(prefix).mkdir(parents=True)
    spl.launcher_path(prefix).symlink_to(outside)
    exe, downloads = _ensure(prefix, tmp_path)
    assert not exe.is_symlink() and exe.read_bytes() == b"stub"
    assert outside.read_bytes() == b"private"


def test_a_launcher_that_is_already_there_is_not_downloaded_again(prefix, tmp_path):  # held
    exe, _ = _ensure(prefix, tmp_path)
    again, downloads = _ensure(
        prefix, tmp_path, download=lambda url, dest: pytest.fail("downloaded twice")
    )
    assert again == exe and downloads == []


def test_a_cancelled_download_stops_play_and_leaves_nothing(prefix, tmp_path):  # held
    def cancel_download(url, dest):
        Path(dest).write_bytes(b"partial")
        raise Cancelled("stopped")

    with pytest.raises(Cancelled):
        _ensure(prefix, tmp_path, download=cancel_download)
    assert not spl.launcher_path(prefix).exists()
    assert not (tmp_path / "data" / "silverpalace").exists()  # no empty cache folder left (#2453)


def test_a_failed_download_leaves_no_installer_behind(prefix, tmp_path):  # held
    def broken(url, dest):
        Path(dest).write_bytes(b"partial")
        raise OSError("connection reset")

    with pytest.raises(spl.SilverPalaceLauncherError, match="connection reset"):
        _ensure(prefix, tmp_path, download=broken)
    assert not (tmp_path / "data" / "silverpalace").exists()  # no empty cache folder left (#2453)


def test_a_failed_unpack_leaves_no_installer_behind(prefix, tmp_path):  # held
    def failing_7z(argv, **_kw):
        out = Path(next(a for a in argv if a.startswith("-o"))[2:])
        (out / "half.txt").write_bytes(b"x")

        class R:
            returncode = 2
            stderr = "Data Error"

        return R()

    with pytest.raises(spl.SilverPalaceLauncherError, match="Data Error"):
        _ensure(prefix, tmp_path, run=failing_7z)
    assert not spl.launcher_path(prefix).exists()
    assert not (tmp_path / "data" / "silverpalace").exists()  # no empty cache folder left (#2453)


def test_a_payload_with_launcher_exe_but_no_app_folder_installs_nothing(prefix, tmp_path):  # held
    def stub_only(out: Path) -> None:
        (out / "Launcher.exe").write_bytes(b"stub")

    with pytest.raises(spl.SilverPalaceLauncherError, match=APP):
        _ensure(prefix, tmp_path, payload=stub_only)
    assert not spl.launcher_dir(prefix).exists()


def test_a_link_in_the_payload_tree_is_skipped(prefix, tmp_path):  # held
    def with_link(out: Path) -> None:
        _payload(out)
        (out / "evil.txt").symlink_to("/etc/hostname")

    exe, _ = _ensure(prefix, tmp_path, payload=with_link)
    assert exe.is_file()
    assert not (exe.parent / "evil.txt").exists()
    assert not os.path.lexists(exe.parent / "evil.txt")
