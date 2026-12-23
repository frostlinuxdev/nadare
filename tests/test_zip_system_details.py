# SPDX-License-Identifier: GPL-3.0-or-later
"""The diagnostic zip's own report.txt names the distro, kernel and session."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from nadare.core import logview, report, sandbox

KERNEL = "Linux 6.16.12-valve12-1-neptune-616-gb1d2f3a4c5e6 x86_64 GNU/Linux"
SESSION_KEYS = (
    "SteamDeck",
    "SteamGamepadUI",
    "GAMESCOPE_WAYLAND_DISPLAY",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_DESKTOP",
    "DESKTOP_SESSION",
)


@pytest.fixture
def system(tmp_path: Path, monkeypatch):
    host, own = tmp_path / "host-os-release", tmp_path / "own-os-release"
    host.write_text('NAME="SteamOS"\nPRETTY_NAME="SteamOS Holo"\n', encoding="utf-8")
    own.write_text('PRETTY_NAME="KDE Flatpak runtime"\n', encoding="utf-8")
    monkeypatch.setattr(report, "HOST_OS_RELEASE", host)
    monkeypatch.setattr(report, "OS_RELEASE", own)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(report, "_command", lambda _runner, _args, **_kw: KERNEL)
    for key in SESSION_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    return host


def saved(tmp_path: Path, **options) -> str:
    logs = tmp_path / "logs"
    logs.mkdir()
    dest = tmp_path / "out.zip"
    logview.diagnostic_bundle(["silverpalace"], logs, dest, **options)
    with zipfile.ZipFile(dest) as archive:
        return archive.read("report.txt").decode("utf-8")


@pytest.mark.parametrize("redact", [True, False])
@pytest.mark.parametrize("scope", [{"profile": "silverpalace"}, {"app_only": True}, {}])
def test_the_zip_names_the_host_system(tmp_path, system, redact, scope):
    lines = saved(tmp_path, redact=redact, **scope).splitlines()
    assert "Distro: SteamOS Holo" in lines  # the host's, not the Flatpak runtime's
    assert f"Kernel: {KERNEL}" in lines
    assert "Session: wayland / Wayland / KDE" in lines


def test_game_mode_is_named(tmp_path, system, monkeypatch):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "gamescope")
    text = saved(tmp_path, profile="silverpalace")
    assert "Session: wayland / Wayland / gamescope (Game Mode)" in text.splitlines()


def test_an_unreadable_host_file_never_names_the_runtime(tmp_path, system, monkeypatch):
    system.unlink()
    text = saved(tmp_path, profile="silverpalace")
    assert "KDE Flatpak runtime" not in text
    assert "Distro: unavailable" in text


def test_outside_flatpak_the_system_file_is_read(tmp_path, system, monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    report.OS_RELEASE.write_text('PRETTY_NAME="CachyOS"\n', encoding="utf-8")
    assert "Distro: CachyOS" in saved(tmp_path, profile="silverpalace").splitlines()


def test_a_supplied_report_is_not_given_the_lines_twice(tmp_path, system):
    text = saved(tmp_path, report_text="# Nadare support report\nDistro: SteamOS Holo\n")
    assert text.count("Distro:") == 1


def test_the_hostname_is_not_asked_for(tmp_path, system, monkeypatch):
    asked: list[list[str]] = []
    monkeypatch.setattr(report, "_command", lambda _r, args, **_kw: asked.append(args) or KERNEL)
    saved(tmp_path, profile="silverpalace")
    assert asked == [["uname", "-srmo"]]
