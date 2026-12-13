# SPDX-License-Identifier: GPL-3.0-or-later
"""#2282 gaps 1 and 3: Gaming Mode shortcut launches that need the user.

Gap 1: a ``nadare launch`` from a Steam shortcut that is refused because the user must act (no
usable login, code 3, or a published game update the launch does not apply) opens Nadare on
that game's page in Gaming Mode, right after the refusal window. Other refusals (maintenance,
crashes, generic errors), desktop sessions and terminals keep today's behaviour. The exit code
does not change.

Gap 3: adding a Steam shortcut while Steam runs explains, in Gaming Mode, that Steam always
runs there, so Steam shortcuts are added from Desktop Mode.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from nadare import app, launchnotice
from nadare.core import shortcuts
from nadare.core.backends import BackendError
from nadare.core.config import Config

#: The real function, saved before conftest's autouse stub replaces it for every test.
_REAL_OPEN_GAME_PAGE = getattr(launchnotice, "open_game_page", None)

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


class _Backend:
    account_notice = ""

    def __init__(self, error: BackendError | None = None) -> None:
        self._error = error
        self.launched = False

    def requires_notice_ack(self) -> bool:
        return False

    def launch(self) -> int:
        if self._error is not None:
            raise self._error
        self.launched = True
        return 0


@pytest.fixture
def session(monkeypatch):
    """No terminal, a display, notifications and the refusal window captured."""
    for key in _GAMEMODE_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from nadare.gui import notify

    events: list[tuple] = []
    monkeypatch.setattr(notify, "send", lambda s, b="": events.append(("note", s, b)) or True)
    monkeypatch.setattr(
        launchnotice, "show_dialog", lambda t, b, **k: events.append(("dialog", t, b)) or True
    )
    monkeypatch.setattr(
        launchnotice,
        "open_game_page",
        lambda name: events.append(("open", name)) or True,
        raising=False,
    )
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    return events


def _gaming_mode(monkeypatch) -> None:
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "gamescope")


def _run(monkeypatch, tmp_path, backend) -> int:
    path = _config(tmp_path)
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    return app.run_cli(["-c", str(path), "launch", "-p", "czn"])


def _opened(events) -> list[str]:
    return [e[1] for e in events if e[0] == "open"]


# ---- gap 1: which refusals open the game page -----------------------------------------------
def test_login_required_in_gaming_mode_opens_the_game_page_after_the_window(
    tmp_path, monkeypatch, session
):
    _gaming_mode(monkeypatch)
    backend = _Backend(BackendError("No STOVE login is saved on this device yet.", 3))
    assert _run(monkeypatch, tmp_path, backend) == 3
    assert _opened(session) == ["czn"]
    kinds = [e[0] for e in session]
    assert kinds.index("dialog") < kinds.index("open")
    dialog = next(e for e in session if e[0] == "dialog")
    assert "Nadare opens on this game's page next." in dialog[2]
    assert "Open Nadare for details." not in dialog[2]


def test_pending_direct_update_in_gaming_mode_opens_the_game_page(
    tmp_path, monkeypatch, session
):
    _gaming_mode(monkeypatch)
    message = "Update needed: open Nadare to update CZN (installed 1.0, latest 1.1)"
    monkeypatch.setattr(launchnotice, "_direct_update_needed", lambda b, n: message)
    backend = _Backend()
    assert _run(monkeypatch, tmp_path, backend) == 1
    assert backend.launched is False
    assert _opened(session) == ["czn"]


@pytest.mark.parametrize(
    "error",
    [
        BackendError("STOVE is under maintenance.", 7),
        BackendError("the game crashed", 1),
        BackendError("Could not refresh the saved login: no internet connection.", 4),
    ],
)
def test_other_refusals_in_gaming_mode_do_not_open_nadare(
    tmp_path, monkeypatch, session, error
):
    _gaming_mode(monkeypatch)
    assert _run(monkeypatch, tmp_path, _Backend(error)) == error.code
    assert _opened(session) == []
    dialog = next(e for e in session if e[0] == "dialog")
    assert "Open Nadare for details." in dialog[2]


def test_login_required_on_the_desktop_keeps_todays_behaviour(tmp_path, monkeypatch, session):
    assert _run(monkeypatch, tmp_path, _Backend(BackendError("log in first", 3))) == 3
    assert _opened(session) == []
    note = next(e for e in session if e[0] == "note")
    assert "Open Nadare for details." in note[2]


def test_login_required_in_gaming_mode_without_a_display_opens_nothing(
    tmp_path, monkeypatch, session
):
    _gaming_mode(monkeypatch)
    for key in ("QT_QPA_PLATFORM", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(key, raising=False)
    assert _run(monkeypatch, tmp_path, _Backend(BackendError("log in first", 3))) == 3
    assert _opened(session) == []


def test_login_required_from_a_terminal_opens_nothing(tmp_path, monkeypatch, session):
    _gaming_mode(monkeypatch)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: True)
    assert _run(monkeypatch, tmp_path, _Backend(BackendError("log in first", 3))) == 3
    assert _opened(session) == []


def test_a_failing_open_never_changes_the_exit_code(tmp_path, monkeypatch, session):
    _gaming_mode(monkeypatch)

    def boom(_name):
        raise RuntimeError("no way to start")

    monkeypatch.setattr(launchnotice, "open_game_page", boom, raising=False)
    assert _run(monkeypatch, tmp_path, _Backend(BackendError("log in first", 3))) == 3


# ---- gap 1: how the game page is opened -----------------------------------------------------
def test_open_game_page_starts_the_gui_on_that_profile_detached(monkeypatch):
    started: list[tuple[list[str], dict]] = []

    class _Popen:
        def __init__(self, argv, **kwargs):
            started.append((list(argv), kwargs))

    monkeypatch.setattr(shortcuts, "launcher_argv", lambda *a, **k: ["/opt/Nadare.AppImage"])
    monkeypatch.setattr(subprocess, "Popen", _Popen)
    monkeypatch.setenv("NADARE_GITHUB_TOKEN", "x")
    assert _REAL_OPEN_GAME_PAGE("czn") is True
    assert len(started) == 1
    argv, kwargs = started[0]
    # ``nadare gui --profile`` goes through the single-instance path: a running Nadare is
    # raised on that game instead of a second one starting.
    assert argv == ["/opt/Nadare.AppImage", "gui", "--profile", "czn"]
    assert kwargs.get("start_new_session") is True
    assert kwargs.get("stdin") == subprocess.DEVNULL
    assert "NADARE_GITHUB_TOKEN" not in kwargs.get("env", {})


def test_open_game_page_reports_a_start_failure(monkeypatch):
    def fail(*_a, **_k):
        raise OSError("no such file")

    monkeypatch.setattr(shortcuts, "launcher_argv", lambda *a, **k: ["/missing/nadare"])
    monkeypatch.setattr(subprocess, "Popen", fail)
    assert _REAL_OPEN_GAME_PAGE("czn") is False


# ---- gap 3: adding a Steam shortcut while Steam runs ----------------------------------------
@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(shortcuts, "steam_running", lambda *a, **k: True)
    for key in _GAMEMODE_KEYS:
        monkeypatch.delenv(key, raising=False)
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("ark", backend="wine", title="Arknights")
    return cfg


def test_steam_add_in_gaming_mode_says_to_use_desktop_mode(library, monkeypatch):
    from nadare.gui.main_window_parts import shortcuts as gui_shortcuts

    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "gamescope")
    ok, text = gui_shortcuts.apply_shortcut(library, "ark", "steam-add")
    assert ok is False
    assert text == (
        "In Gaming Mode Steam is always running, so add Steam shortcuts from Desktop Mode "
        "with Steam closed."
    )


def test_steam_add_on_the_desktop_still_says_to_close_steam(library, monkeypatch):
    from nadare.gui.main_window_parts import shortcuts as gui_shortcuts

    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    ok, text = gui_shortcuts.apply_shortcut(library, "ark", "steam-add")
    assert ok is False
    assert "Close Steam first" in text
    assert "Desktop Mode" not in text
