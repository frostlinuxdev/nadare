# SPDX-License-Identifier: GPL-3.0-or-later
"""Mongil/Netmarble sign-in from a Steam shortcut, follow-ups (#2283).

- an unreadable keyring is logged (type names only, never a value);
- "Remember me" counts the sealed copy when it decides whether a login can be kept;
- a refusal whose notification was not delivered falls back to the window on the desktop;
- ``systemd-creds`` runs without Steam's ``LD_PRELOAD`` or the bundle's ``LD_LIBRARY_PATH``.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from _backend_helpers import make_context, write_exe
from _gui_settle import settle

from nadare import launchnotice
from nadare.backends import direct, nmlogin
from nadare.core import sandbox, sealed
from nadare.core.secrets import SecretStoreError

_GAMEMODE_KEYS = ("SteamGamepadUI", "SteamDeck", "GAMESCOPE_WAYLAND_DISPLAY", "SteamOS")


# ---- 1. the swallowed keyring error is logged ---------------------------------------------
class KeyringLocked(Exception):
    pass


def _mongil(tmp_path):
    values = {"prefix": str(tmp_path / "pfx"), "remember_me": True}
    backend = direct.MongilBackend(make_context(tmp_path, "direct-mongil", values, "mongil"))
    write_exe(backend.install_dir() / "STARDIVE.exe", "MZ")
    return backend


def test_an_unreadable_keyring_is_logged_without_the_value(tmp_path, monkeypatch, caplog):
    nmlogin.reset_process_state()

    class Store:
        def get(self, profile):
            try:
                raise KeyringLocked("secret-token-xyz")
            except KeyringLocked as exc:
                raise SecretStoreError("keyring read failed: secret-token-xyz") from exc

    monkeypatch.setattr(nmlogin, "_store", lambda: Store())
    backend = _mongil(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="nadare.backends.nmlogin"):
        session, unreadable = backend._session_checked()
    nmlogin.reset_process_state()

    assert session is None and unreadable is True
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == nmlogin.log.name)
    assert "SecretStoreError" in text and "KeyringLocked" in text
    assert "secret-token-xyz" not in caplog.text
    assert not any(r.exc_info for r in caplog.records)


# ---- 2. "Remember me" uses the same store settings as the login ----------------------------
def test_remember_me_stays_on_where_only_sealing_works(tmp_path, monkeypatch):
    pytest.importorskip("PyQt6.QtWidgets")
    from PyQt6.QtWidgets import QApplication

    from nadare.backends.czn.backend import REMEMBER_NOTICE
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    _app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.add_profile("czn", backend="stove-czn", title="Chaos Zero Nightmare")
    window = MainWindow(config)
    window.controller.start = lambda *a, **k: True
    window.open_game("czn")
    monkeypatch.setenv("NADARE_NO_KEYRING", "1")  # no keyring in this process
    monkeypatch.setattr(sealed, "available", lambda: True)  # but systemd-creds works
    monkeypatch.setattr("nadare.gui.main_window.QMessageBox.information", lambda *a, **k: None)
    window.game.remember.click()
    window._remember_notice["czn"] = REMEMBER_NOTICE
    window._show_remember_notice("czn")
    settle(_app)
    try:
        assert window.game.remember.isChecked()
        assert Config.load(tmp_path / "config.json").profile("czn").get("remember_me") is True
    finally:
        window.close()


# ---- 3. an undelivered notification falls back to the window -------------------------------
class _Config:
    profiles = {"mongil": {"title": "Mongil"}}


@pytest.fixture
def desktop(monkeypatch):
    for key in _GAMEMODE_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    dialogs: list[tuple[str, str]] = []
    monkeypatch.setattr(
        launchnotice, "show_dialog", lambda t, b, **k: dialogs.append((t, b)) or True
    )
    return dialogs


def _notify(monkeypatch, result):
    from nadare.gui import notify

    def send(summary, body=""):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(notify, "send", send)


def test_desktop_shows_the_window_when_the_notification_was_not_delivered(monkeypatch, desktop):
    monkeypatch.setenv("DISPLAY", ":0")
    _notify(monkeypatch, False)
    launchnotice.refused(_Config(), "mongil", "Log in first.")
    assert [t for t, _ in desktop] == ["Mongil did not start"]
    assert "Log in first." in desktop[0][1]


def test_desktop_shows_the_window_when_notify_raises(monkeypatch, desktop):
    monkeypatch.setenv("DISPLAY", ":0")
    _notify(monkeypatch, RuntimeError("no bus"))
    launchnotice.refused(_Config(), "mongil", "Log in first.")
    assert len(desktop) == 1


def test_desktop_keeps_notification_only_when_it_was_delivered(monkeypatch, desktop):
    monkeypatch.setenv("DISPLAY", ":0")
    _notify(monkeypatch, True)
    launchnotice.refused(_Config(), "mongil", "Log in first.")
    assert desktop == []


def test_no_display_means_no_window(monkeypatch, desktop):
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(key, raising=False)
    _notify(monkeypatch, False)
    launchnotice.refused(_Config(), "mongil", "Log in first.")
    assert desktop == []


def test_game_mode_still_shows_one_window_when_notify_fails(monkeypatch, desktop):
    monkeypatch.setenv("SteamGamepadUI", "1")
    monkeypatch.setenv("DISPLAY", ":0")
    _notify(monkeypatch, False)
    launchnotice.refused(_Config(), "mongil", "Log in first.")
    assert len(desktop) == 1


# ---- 4. systemd-creds gets a clean loader environment --------------------------------------
@pytest.fixture
def seen_env(monkeypatch):
    envs: list[dict[str, str]] = []

    def run(argv, **kwargs):
        envs.append(dict(kwargs.get("env") or {}))
        return subprocess.CompletedProcess(argv, 0, stdout="sealed", stderr="")

    monkeypatch.setattr(sealed, "_run", run)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setenv("LD_PRELOAD", "/home/u/.steam/ubuntu12_64/gameoverlayrenderer.so")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    return envs


def test_systemd_creds_runs_without_ld_preload(seen_env):
    assert sealed._creds("encrypt", "netmarble:mongil", "x") == "sealed"
    assert "LD_PRELOAD" not in seen_env[0]
    assert seen_env[0]["XDG_RUNTIME_DIR"] == "/run/user/1000"  # the rest is kept


def test_frozen_build_gives_systemd_creds_the_host_library_path(monkeypatch, seen_env):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/.mount_Nadare/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")
    sealed._creds("decrypt", "netmarble:mongil", "x")
    assert seen_env[0].get("LD_LIBRARY_PATH") == "/usr/local/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in seen_env[0]
    # The parent process keeps its own value.
    assert os.environ["LD_LIBRARY_PATH"] == "/tmp/.mount_Nadare/_internal"


def test_frozen_build_without_a_host_value_drops_the_library_path(monkeypatch, seen_env):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/.mount_Nadare/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    sealed._creds("decrypt", "netmarble:mongil", "x")
    assert "LD_LIBRARY_PATH" not in seen_env[0]


def test_a_source_run_keeps_the_users_library_path(monkeypatch, seen_env):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/mylibs")
    sealed._creds("decrypt", "netmarble:mongil", "x")
    assert seen_env[0].get("LD_LIBRARY_PATH") == "/opt/mylibs"


def test_systemd_creds_still_gets_no_launcher_secrets(monkeypatch, seen_env):
    monkeypatch.setenv("NADARE_EXAMPLE_TOKEN", "not-for-children")
    sealed._creds("encrypt", "netmarble:mongil", "x")
    assert "NADARE_EXAMPLE_TOKEN" not in seen_env[0]
