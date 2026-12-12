# SPDX-License-Identifier: GPL-3.0-or-later
"""Without the host escape, the Flatpak still finds the Desktop folder (#2290).

A Flatpak without ``org.freedesktop.Flatpak`` cannot run ``flatpak-spawn --host``: the call
fails (or the program is missing). Desktop shortcuts then go to ``~/Desktop`` on the host.
"""

from __future__ import annotations

import subprocess

import pytest

from nadare.core import shortcuts


@pytest.fixture
def host_home(tmp_path, monkeypatch):
    home = tmp_path / "home" / "player"
    home.mkdir(parents=True)
    monkeypatch.setenv("NADARE_FLATPAK", "1")
    monkeypatch.setenv("HOST_HOME", str(home))
    return home


def test_a_refused_host_call_falls_back_to_the_home_desktop(host_home, monkeypatch):
    monkeypatch.setattr(shortcuts.shutil, "which", lambda name, *_a, **_k: None)
    calls = []

    def refused(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 1, "", "Portal call failed: access denied")

    monkeypatch.setattr(subprocess, "run", refused)
    assert shortcuts.desktop_dir() == host_home / "Desktop"
    assert calls[0][:2] == ["flatpak-spawn", "--host"]


def test_a_missing_flatpak_spawn_falls_back_to_the_home_desktop(host_home, monkeypatch):
    monkeypatch.setattr(shortcuts.shutil, "which", lambda name, *_a, **_k: None)

    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(subprocess, "run", missing)
    assert shortcuts.desktop_dir() == host_home / "Desktop"


def test_localized_desktop_inside_sandbox(host_home, monkeypatch):
    monkeypatch.setattr(shortcuts.shutil, "which", lambda name, *_a, **_k: "/usr/bin/xdg-user-dir")

    def local(argv, **kwargs):
        assert argv == ["/usr/bin/xdg-user-dir", "DESKTOP"]
        return subprocess.CompletedProcess(argv, 0, f"{host_home}/Bureau\n", "")

    monkeypatch.setattr(subprocess, "run", local)
    assert shortcuts.desktop_dir() == host_home / "Bureau"
