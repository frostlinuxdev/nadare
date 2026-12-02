# SPDX-License-Identifier: GPL-3.0-or-later
"""#2113: a refused launch from Steam Game Mode must show why.

1. Every refusal path of ``nadare launch`` before the game starts calls ``launchnotice.refused*``
   (including missing/unusable ``-c`` config files, not installed, pre-launch update failure,
   holds, account notices and CZN maintenance exit 7).
2. In Steam Game Mode (gamescope session) with no terminal, ``launchnotice.refused`` also shows
   a Qt message box with title ``<Game> did not start``, the reason, one OK button and a ~30 s
   auto-close timer. Desktop sessions keep notification-only; a terminal suppresses both.
3. Missing Qt, no display or any dialog failure never changes the process exit code.
"""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from nadare import app, launchnotice
from nadare.backends.czn.backend_parts.shared import AUTH_EXIT_MESSAGES
from nadare.core import holds, launchgate, paths, steamdeck
from nadare.core.backends import BackendError, BackendNotInstalled
from nadare.core.config import Config
from nadare.core.events import Cancelled

_GAMEMODE_KEYS = (
    "SteamDeck",
    "SteamGamepadUI",
    "GAMESCOPE_WAYLAND_DISPLAY",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_DESKTOP",
    "DESKTOP_SESSION",
)


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.add_profile("czn", backend="wine", title="Chaos Zero Nightmare")
    cfg.save()
    return path


class _BackendDouble:
    def __init__(
        self, *, action=None, needs_notice: bool = False, account_notice: str = ""
    ) -> None:
        self._action = action
        self._needs_notice = needs_notice
        self.account_notice = account_notice

    def requires_notice_ack(self) -> bool:
        return self._needs_notice

    def launch(self) -> int:
        if self._action is not None:
            return self._action()
        return 0


@pytest.fixture
def desktop_env(monkeypatch):
    for key in _GAMEMODE_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")


@pytest.fixture
def capture_notices(monkeypatch):
    notes: list[tuple[str, str]] = []
    dialogs: list[tuple[str, str]] = []
    from nadare.gui import notify

    monkeypatch.setattr(notify, "send", lambda s, b="": notes.append((s, b)) or True)
    if hasattr(launchnotice, "show_dialog"):
        monkeypatch.setattr(
            launchnotice, "show_dialog", lambda t, b, **k: dialogs.append((t, b)) or True
        )
    return notes, dialogs


# ---- 1. every refusal path calls launchnotice.refused* ---------------------------------
def test_refusal_not_installed_notifies(tmp_path, monkeypatch, desktop_env, capture_notices):
    notes, _ = capture_notices
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendNotInstalled("missing", 1))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 1
    assert len(notes) == 1
    assert "Chaos Zero Nightmare" in notes[0][0]
    assert "nadare install -p czn" in notes[0][1]


def test_refusal_prelaunch_update_failed_notifies(
    tmp_path, monkeypatch, desktop_env, capture_notices
):
    notes, _ = capture_notices
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(
            BackendError("Update could not finish before starting the game.", 5)
        )
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 5
    assert len(notes) == 1
    assert "Update could not finish" in notes[0][1]


def test_refusal_hold_blocked_notifies(tmp_path, monkeypatch, desktop_env, capture_notices):
    notes, _ = capture_notices
    path = _config(tmp_path)
    hold = holds.Hold(
        id="h1",
        kinds=("czn",),
        below=None,
        reason="Anti-cheat update breaks Linux.",
        link="https://example.invalid/hold",
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: _BackendDouble())
    monkeypatch.setattr(
        launchgate, "check", lambda *a, **k: (_ for _ in ()).throw(launchgate.HoldBlocked(hold))
    )
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == launchgate.HOLD_EXIT
    assert len(notes) == 1
    assert "Anti-cheat update breaks Linux." in notes[0][1]


def test_refusal_account_notice_notifies(tmp_path, monkeypatch, desktop_env, capture_notices):
    notes, _ = capture_notices
    path = _config(tmp_path)
    backend = _BackendDouble(needs_notice=True, account_notice="Account safety notice.")
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 2
    assert len(notes) == 1
    assert "account notice" in notes[0][1].lower()


def test_refusal_czn_maintenance_exit_7_notifies(
    tmp_path, monkeypatch, desktop_env, capture_notices
):
    notes, _ = capture_notices
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(AUTH_EXIT_MESSAGES[7], 7))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 7
    assert len(notes) == 1
    assert "Chaos Zero Nightmare did not start" in notes[0][0]
    assert "maintenance" in notes[0][1].lower()


def test_refusal_missing_config_file_notifies(tmp_path, monkeypatch, desktop_env, capture_notices):
    notes, _ = capture_notices
    missing = tmp_path / "missing-config.json"
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(missing), "launch", "-p", "czn"]) == 2
    assert len(notes) == 1
    assert "czn" in notes[0][0]
    assert "config file not found" in notes[0][1]


def test_refusal_missing_config_file_other_command_does_not_notify(
    tmp_path, monkeypatch, desktop_env, capture_notices
):
    notes, _ = capture_notices
    missing = tmp_path / "missing-config.json"
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(missing), "status", "-p", "czn"]) == 2
    assert notes == []


def test_refusal_unusable_config_path_notifies(tmp_path, monkeypatch, desktop_env, capture_notices):
    notes, _ = capture_notices
    bad = tmp_path / "too-long.json"
    real_exists = Path.exists

    def fake_exists(self: Path) -> bool:
        if self == bad:
            raise OSError(36, "File name too long")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(bad), "launch", "-p", "czn"]) == 2
    assert len(notes) == 1
    assert "czn" in notes[0][0]
    assert "File name too long" in notes[0][1]


def test_refusal_ensure_dirs_oserror_notifies(tmp_path, monkeypatch, desktop_env, capture_notices):
    notes, _ = capture_notices
    monkeypatch.setattr(
        paths, "ensure_dirs", lambda: (_ for _ in ()).throw(OSError("read-only filesystem"))
    )
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["launch", "-p", "czn"]) == 1
    assert len(notes) == 1
    assert "read-only filesystem" in notes[0][1]


def test_cancelled_launch_does_not_notify(tmp_path, monkeypatch, desktop_env, capture_notices):
    notes, _ = capture_notices
    path = _config(tmp_path)
    backend = _BackendDouble(action=lambda: (_ for _ in ()).throw(Cancelled()))
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 130
    assert notes == []


# ---- 2. Game Mode detection ------------------------------------------------------------
@pytest.mark.parametrize(
    "env",
    [
        {"SteamDeck": "1"},
        {"SteamGamepadUI": "1"},
        {"GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0"},
        {"XDG_CURRENT_DESKTOP": "gamescope"},
        {"XDG_CURRENT_DESKTOP": "GAMESCOPE"},
        {"XDG_CURRENT_DESKTOP": "KDE:gamescope"},
        {"XDG_SESSION_DESKTOP": "gamescope"},
        {"DESKTOP_SESSION": "gamescope-wayland"},
    ],
)
def test_in_game_mode_detects_gamescope_and_steam_env(env):
    assert steamdeck.in_game_mode(env) is True


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"XDG_CURRENT_DESKTOP": "KDE"},
        {"XDG_CURRENT_DESKTOP": "ubuntu:GNOME", "DESKTOP_SESSION": "ubuntu"},
        {"SteamDeck": "0", "SteamGamepadUI": "0", "GAMESCOPE_WAYLAND_DISPLAY": ""},
        {"XDG_CURRENT_DESKTOP": "notgamescope"},
        {"DESKTOP_SESSION": "mygamescope"},
    ],
)
def test_in_game_mode_is_false_on_regular_desktop(env):
    assert steamdeck.in_game_mode(env) is False


# ---- 3. Game Mode vs desktop vs terminal dispatch --------------------------------------
def test_gamemode_without_terminal_shows_window_and_notification(
    tmp_path, monkeypatch, desktop_env, capture_notices
):
    notes, dialogs = capture_notices
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "gamescope")
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(AUTH_EXIT_MESSAGES[7], 7))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)

    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 7
    assert len(notes) == 1
    assert len(dialogs) == 1
    title, body = dialogs[0]
    assert title == "Chaos Zero Nightmare did not start"
    assert "maintenance" in body.lower()
    assert "Open Nadare for details." in body


def test_gamemode_shows_window_even_when_desktop_notification_fails(
    tmp_path, monkeypatch, desktop_env
):
    from nadare.gui import notify

    dialogs: list[tuple[str, str]] = []
    monkeypatch.setenv("SteamGamepadUI", "1")
    monkeypatch.setattr(
        notify, "send", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no bus"))
    )
    monkeypatch.setattr(
        launchnotice, "show_dialog", lambda t, b, **k: dialogs.append((t, b)) or True
    )
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(AUTH_EXIT_MESSAGES[7], 7))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)

    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 7
    assert len(dialogs) == 1
    assert dialogs[0][0] == "Chaos Zero Nightmare did not start"


def test_desktop_without_terminal_sends_notification_only(
    tmp_path, monkeypatch, desktop_env, capture_notices
):
    notes, dialogs = capture_notices
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(AUTH_EXIT_MESSAGES[7], 7))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)

    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 7
    assert len(notes) == 1
    assert dialogs == []


def test_terminal_in_gamemode_shows_neither_notification_nor_window(
    tmp_path, monkeypatch, desktop_env, capture_notices
):
    notes, dialogs = capture_notices
    monkeypatch.setenv("SteamDeck", "1")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "gamescope")
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(AUTH_EXIT_MESSAGES[7], 7))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: True)

    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 7
    assert notes == []
    assert dialogs == []


# ---- 4. window widget, auto-close timeout, and failure safety --------------------------
@pytest.mark.parametrize(
    "env, expected",
    [
        ({}, False),
        ({"DISPLAY": "", "WAYLAND_DISPLAY": "", "QT_QPA_PLATFORM": ""}, False),
        ({"DISPLAY": ":0"}, True),
        ({"WAYLAND_DISPLAY": "wayland-0"}, True),
        ({"QT_QPA_PLATFORM": "offscreen"}, True),
    ],
)
def test_has_display_checks_qt_display_env(env, expected):
    assert launchnotice.has_display(env) is expected


def test_show_dialog_builds_ok_box_and_auto_closes(monkeypatch):
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import QDialog, QMessageBox

    seen: dict[str, object] = {}

    def inspecting_exec(box: QMessageBox) -> int:
        timers = box.findChildren(QTimer)
        seen["title"] = box.windowTitle()
        seen["text"] = box.text()
        seen["format"] = box.textFormat()
        seen["buttons"] = box.standardButtons()
        seen["default"] = box.defaultButton()
        seen["ok_btn"] = box.button(QMessageBox.StandardButton.Ok)
        seen["timers"] = [(t.isSingleShot(), t.isActive(), t.interval()) for t in timers]
        if not any(t.isActive() for t in timers):
            raise AssertionError("auto-close timer was not started")
        return QDialog.exec(box)

    monkeypatch.setattr(QMessageBox, "exec", inspecting_exec)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    assert 20_000 <= launchnotice.DIALOG_TIMEOUT_MS <= 60_000
    started = time.monotonic()
    ok = launchnotice.show_dialog(
        "Chaos Zero Nightmare did not start",
        "Under maintenance.\nOpen Nadare for details.",
        timeout_ms=60,
    )
    elapsed = time.monotonic() - started

    assert ok is True
    assert elapsed < 3.0
    assert seen["title"] == "Chaos Zero Nightmare did not start"
    assert seen["text"] == "Under maintenance.\nOpen Nadare for details."
    assert seen["format"] == Qt.TextFormat.PlainText
    assert seen["buttons"] == QMessageBox.StandardButton.Ok
    assert seen["default"] is seen["ok_btn"]
    assert seen["timers"] == [(True, True, 60)]


def test_window_failure_exception_keeps_exit_code(tmp_path, monkeypatch, desktop_env):
    from nadare.gui import notify

    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "gamescope")
    monkeypatch.setattr(notify, "send", lambda *a, **k: True)
    monkeypatch.setattr(
        launchnotice, "show_dialog", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no qt"))
    )
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(AUTH_EXIT_MESSAGES[7], 7))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)

    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 7


def test_missing_pyqt6_keeps_exit_code(tmp_path, monkeypatch, desktop_env):
    from nadare.gui import notify

    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "gamescope")
    monkeypatch.setattr(notify, "send", lambda *a, **k: True)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)

    real_import = builtins.__import__

    def no_qt(name, *args, **kwargs):
        if name.startswith("PyQt6"):
            raise ImportError("PyQt6 not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_qt)
    assert (
        launchnotice.show_dialog("Chaos Zero Nightmare did not start", "Under maintenance.")
        is False
    )
    path = _config(tmp_path)
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(AUTH_EXIT_MESSAGES[7], 7))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)

    assert app.run_cli(["-c", str(path), "launch", "-p", "czn"]) == 7


def test_no_display_skips_dialog_and_keeps_exit_code_in_subprocess(tmp_path):
    """Without DISPLAY, WAYLAND_DISPLAY or QT_QPA_PLATFORM, Qt must not SIGABRT the launch."""
    cfg = _config(tmp_path)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM", "DBUS_SESSION_BUS_ADDRESS")
    }
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    env["SteamDeck"] = "1"
    env["XDG_CURRENT_DESKTOP"] = "gamescope"
    env["XDG_CONFIG_HOME"] = str(tmp_path / "cfg")
    env["XDG_DATA_HOME"] = str(tmp_path / "data")
    env["XDG_STATE_HOME"] = str(tmp_path / "state")
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")

    script = (
        "import sys\n"
        "from nadare import app, launchnotice\n"
        "from nadare.core.backends import BackendError\n"
        "assert launchnotice.show_dialog('t', 'b') is False\n"
        "class _B:\n"
        "    def requires_notice_ack(self): return False\n"
        "    def launch(self): raise BackendError('under maintenance', 7)\n"
        "app.create_backend = lambda *a, **k: _B()\n"
        "launchnotice.has_terminal = lambda: False\n"
        f"sys.exit(app.run_cli(['-c', {str(cfg)!r}, 'launch', '-p', 'czn']))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert done.returncode == 7, f"expected 7, got {done.returncode}: {done.stderr}"
    assert "under maintenance" in done.stderr
