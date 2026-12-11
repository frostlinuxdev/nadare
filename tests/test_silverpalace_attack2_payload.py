# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Round 2: the installer payload must hold a real ``Launcher.exe`` and a real app (#1979).

Round 1 made the check ask for plain files, so an empty folder or a link can no longer pass
as "the launcher is there". The check is still a Linux name match on a Windows installer's
tree, so this file attacks both directions: a layout Windows would accept but Linux refuses
(the game cannot be played at all), and a layout the check accepts while the copy layer
leaves no app behind (``Launcher.exe`` exists and is trusted forever).

"""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core import silverpalace_launcher as spl

APP = "SilverPalaceLauncherGlobal.exe"
VERSIONED = "1.2.8.2345"


@pytest.fixture
def prefix(tmp_path):
    root = tmp_path / "prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return root


def _ensure(prefix, tmp_path, payload, **kw):
    """Run ``ensure_launcher`` with fakes; returns ``(exe, downloads)``."""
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
    return spl.ensure_launcher(prefix, data_dir=tmp_path / "data", **kw), downloads


# ----------------------------------- names Windows resolves and Linux does not
@pytest.mark.xfail(
    strict=True,
    reason="known: only if the publisher repacks; a new installer needs a new pin",
)
def test_an_installer_that_ships_its_files_in_another_case_is_installed(prefix, tmp_path):
    """Windows paths are case-insensitive; the installer may name its files any way.

    The check asks for exactly ``Launcher.exe`` and ``SilverPalaceLauncherGlobal.exe``, so a
    publisher's installer that stores ``launcher.exe`` is refused as "does not contain
    Launcher.exe" — the message is wrong and Play can never start the game, with no way out
    in the UI. Nadare's own folder names are what later Plays look for, so the copy has to
    use them.
    """

    def payload(out: Path) -> None:
        (out / VERSIONED).mkdir(parents=True)
        (out / VERSIONED / APP.lower()).write_bytes(b"app")
        (out / "launcher.exe").write_bytes(b"stub")

    exe, _ = _ensure(prefix, tmp_path, payload)
    assert exe.is_file() and exe.read_bytes() == b"stub"
    assert (exe.parent / VERSIONED / APP).is_file()


@pytest.mark.xfail(
    strict=True,
    reason="known: only if the publisher repacks; a new installer needs a new pin",
)
def test_an_installer_that_keeps_the_app_a_folder_deeper_is_installed(prefix, tmp_path):
    """The copy layer copies the whole tree, so only the check's one-level glob refuses it.

    A publisher that adds a folder level (``<vendor>/<version>/``) would make every Play fail
    with "the publisher's installer does not contain ..." although the launcher is in there.
    """

    def payload(out: Path) -> None:
        (out / "vendor" / VERSIONED).mkdir(parents=True)
        (out / "vendor" / VERSIONED / APP).write_bytes(b"app")
        (out / "Launcher.exe").write_bytes(b"stub")

    exe, _ = _ensure(prefix, tmp_path, payload)
    assert exe.is_file()
    assert any(p.name == APP for p in exe.parent.rglob(APP))


# ---------------------------------- the check accepts what the copy layer then drops
def test_an_app_inside_a_linked_folder_is_refused(prefix, tmp_path):
    """The app is a plain file, but its versioned folder is a link to somewhere outside.

    ``_plain_file(app)`` follows the folder link, so the check passes; the copy layer skips
    every top-level link, so what lands is a ``Launcher.exe`` with no app next to it. Every
    later Play then trusts that half install and returns it: the game never starts again and
    no repair path unpacks the installer anew.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / APP).write_bytes(b"app")

    def payload(out: Path) -> None:
        (out / "Launcher.exe").write_bytes(b"stub")
        (out / VERSIONED).symlink_to(outside, target_is_directory=True)

    with pytest.raises(spl.SilverPalaceLauncherError):
        _ensure(prefix, tmp_path, payload)
    assert not spl.launcher_path(prefix).exists()


# ------------------------------------------------------------------------ held cases
def test_an_app_that_is_itself_a_link_is_refused(prefix, tmp_path):  # held
    def payload(out: Path) -> None:
        (out / "Launcher.exe").write_bytes(b"stub")
        (out / VERSIONED).mkdir(parents=True)
        (out / "real.bin").write_bytes(b"app")
        (out / VERSIONED / APP).symlink_to(out / "real.bin")

    with pytest.raises(spl.SilverPalaceLauncherError):
        _ensure(prefix, tmp_path, payload)
    assert not spl.launcher_path(prefix).exists()


def test_a_payload_with_the_app_in_the_right_place_installs(prefix, tmp_path):  # held
    def payload(out: Path) -> None:
        (out / VERSIONED).mkdir(parents=True)
        (out / VERSIONED / APP).write_bytes(b"app")
        (out / "Launcher.exe").write_bytes(b"stub")

    exe, downloads = _ensure(prefix, tmp_path, payload)
    assert exe.is_file() and exe.read_bytes() == b"stub"
    assert (exe.parent / VERSIONED / APP).read_bytes() == b"app"
    assert len(downloads) == 1
