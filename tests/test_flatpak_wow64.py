# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Inside the Flatpak, 32-bit programs always run in Proton's WoW64 mode (#2390, #2400).

Proton's WoW64 mode runs 32-bit Windows programs through the 64-bit side, so they need
neither the i386 Compat extension nor a GL32 driver. Every Proton command in the Flatpak runs
with ``PROTON_USE_WOW64=1``, whether or not those packages are installed: one path, the one
that is tested. Only a missing 64-bit graphics package blocks Play.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core import flatpakgl, protoncmd, sandbox, steamrun
from nadare.core.backends import BackendError

GL64_NV = "org.freedesktop.Platform.GL.nvidia-615-78-08"


def _problem(*refs: str) -> flatpakgl.GlCheck:
    return flatpakgl.GlCheck(False, "missing", "x", refs)


# ---------------------------------------------------------------------------
# when WoW64 is needed
# ---------------------------------------------------------------------------
def test_wow64_is_always_used_inside_the_flatpak(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(flatpakgl, "problem", lambda: None)  # every package present
    assert flatpakgl.wow64_needed()


def test_wow64_needed_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("unexpected")

    monkeypatch.setattr(sandbox, "in_flatpak", boom)
    assert not flatpakgl.wow64_needed()


def test_outside_the_flatpak_wow64_is_never_needed(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    assert not flatpakgl.wow64_needed()


# ---------------------------------------------------------------------------
# the Play guard
# ---------------------------------------------------------------------------
def test_play_is_refused_while_the_64_bit_package_is_missing(monkeypatch):
    monkeypatch.setattr(flatpakgl, "problem", lambda: _problem(GL64_NV))
    with pytest.raises(BackendError):
        flatpakgl.guard_launch(SimpleNamespace(kind="wine"))


def test_play_goes_ahead_when_nothing_is_missing(monkeypatch):
    monkeypatch.setattr(flatpakgl, "problem", lambda: None)
    flatpakgl.guard_launch(SimpleNamespace(kind="wine"))  # no exception


# ---------------------------------------------------------------------------
# every Proton command gets it
# ---------------------------------------------------------------------------
def _direct(monkeypatch):
    monkeypatch.setattr(protoncmd, "resolve_umu", lambda *a, **k: None)
    monkeypatch.setattr(
        sandbox, "proton_direct", lambda proton, prefix, args: (["proton", "run", *args], {})
    )


def _argv(tmp_path, env):
    return protoncmd.proton_argv(
        ["game.exe"], proton=tmp_path / "proton", prefix=tmp_path, env=env, emit=lambda e: None
    )


def test_proton_argv_turns_wow64_on_in_the_flatpak(tmp_path, monkeypatch):
    _direct(monkeypatch)
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    env: dict[str, str] = {}
    _argv(tmp_path, env)
    assert env["PROTON_USE_WOW64"] == "1"


def test_proton_argv_leaves_wow64_off_outside_the_flatpak(tmp_path, monkeypatch):
    _direct(monkeypatch)
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: False)
    env: dict[str, str] = {}
    _argv(tmp_path, env)
    assert "PROTON_USE_WOW64" not in env


def test_a_users_own_wow64_setting_wins(tmp_path, monkeypatch):
    _direct(monkeypatch)
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    env = {"PROTON_USE_WOW64": "0"}
    _argv(tmp_path, env)
    assert env["PROTON_USE_WOW64"] == "0"


def test_proton_argv_through_umu_gets_it_too(tmp_path, monkeypatch):
    from nadare.core import pvlocales, umu, umucheck, umuprefix

    monkeypatch.setattr(protoncmd, "resolve_umu", lambda *a, **k: "/x/umu-run")
    monkeypatch.setattr(umu, "prepare_runtime", lambda *a, **k: True)
    monkeypatch.setattr(umucheck, "refuse_if_changed", lambda *a, **k: None)
    monkeypatch.setattr(umuprefix, "repair_users", lambda *a: None)
    monkeypatch.setattr(umuprefix, "kept_links", lambda *a: [])
    monkeypatch.setattr(pvlocales, "prepare", lambda *a: {})
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    env: dict[str, str] = {}
    _argv(tmp_path, env)
    assert env["PROTON_USE_WOW64"] == "1"


def test_the_steam_installer_helper_gets_it_on_its_direct_path(tmp_path, monkeypatch):
    """The WebView2 installer is 32-bit and is started outside ``proton_argv``."""
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    _argv_, env = steamrun.installer_command(
        umu_run=None,
        proton=tmp_path / "proton",
        compat_data=tmp_path,
        client_path=tmp_path,
        args=["setup.exe"],
        base_env={},
    )
    assert env["PROTON_USE_WOW64"] == "1"


def test_the_steam_installer_helper_leaves_it_off_outside_the_flatpak(tmp_path, monkeypatch):
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: False)
    _argv_, env = steamrun.installer_command(
        umu_run=None,
        proton=tmp_path / "proton",
        compat_data=tmp_path,
        client_path=tmp_path,
        args=["setup.exe"],
        base_env={},
    )
    assert "PROTON_USE_WOW64" not in env


# ---------------------------------------------------------------------------
# a runner too old for WoW64 says so once
# ---------------------------------------------------------------------------
def _runner(tmp_path: Path, script: str) -> Path:
    proton = tmp_path / "runner" / "proton"
    proton.parent.mkdir(parents=True)
    proton.write_text(script)
    return proton


def test_a_runner_that_reads_the_switch_is_supported(tmp_path):
    proton = _runner(tmp_path, 'if "PROTON_USE_WOW64" in self.env: pass\n')
    assert flatpakgl.runner_supports_wow64(proton)


def test_an_older_runner_is_not(tmp_path):
    proton = _runner(tmp_path, "#!/usr/bin/env python3\nprint('old proton')\n")
    assert not flatpakgl.runner_supports_wow64(proton)


def test_an_unreadable_runner_counts_as_supported(tmp_path):
    # Nothing to go on: no warning rather than a wrong one.
    assert flatpakgl.runner_supports_wow64(tmp_path / "missing" / "proton")


def test_proton_argv_warns_about_a_runner_too_old_for_wow64(tmp_path, monkeypatch):
    _direct(monkeypatch)
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    proton = _runner(tmp_path, "print('old proton')\n")
    events = []
    protoncmd.proton_argv(["game.exe"], proton=proton, prefix=tmp_path, env={}, emit=events.append)
    texts = [str(getattr(e, "message", e)) for e in events]
    assert any("WoW64" in t and "runner" in t for t in texts), texts


def test_proton_argv_says_nothing_for_a_current_runner(tmp_path, monkeypatch):
    _direct(monkeypatch)
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    proton = _runner(tmp_path, 'x = "PROTON_USE_WOW64"\n')
    events = []
    protoncmd.proton_argv(["game.exe"], proton=proton, prefix=tmp_path, env={}, emit=events.append)
    assert not any("WoW64" in str(getattr(e, "message", e)) for e in events)
