# SPDX-License-Identifier: GPL-3.0-or-later
"""The graphics banner inside the Flatpak after #2400.

Nadare no longer installs anything at start: the 32-bit packages are not needed (Proton runs
32-bit programs in WoW64 mode), so the automatic install and restart of #2379 are gone. What
stays is the banner for a missing 64-bit NVIDIA package, with its Install button, the Restart
button after an install, and the banner coming back when Play is refused for it.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from nadare.core import flatpakgl, sandbox

GL64 = flatpakgl.GlCheck(
    False,
    "Your NVIDIA driver is 615.78.08, but the Flatpak's 64-bit graphics package for it is "
    "missing, so games will not start.",
    "x",
    ("org.freedesktop.Platform.GL.nvidia-615-78-08",),
)
BAD = GL64


@pytest.fixture
def make_window(qtbot, tmp_path, monkeypatch):
    from nadare.core import artwork
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    monkeypatch.setattr(artwork, "fetch", lambda *args, **kwargs: None)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    seen = SimpleNamespace(installs=[], threads=[], restarts=[], quit=0, busy=0)
    made = []

    def build(problem=BAD, result=(True, "Installed."), gate=None):
        monkeypatch.setattr(flatpakgl, "problem", lambda: problem)

        def install(refs):
            seen.installs.append(refs)
            seen.threads.append(threading.current_thread() is threading.main_thread())
            if gate is not None:
                gate.wait(5)
            return result.pop(0) if isinstance(result, list) else result

        monkeypatch.setattr(flatpakgl, "install_missing", install)
        monkeypatch.setattr(flatpakgl, "can_restart", lambda: True)
        monkeypatch.setattr(
            flatpakgl,
            "restart_nadare",
            lambda sock, **k: seen.restarts.append(sock) or True,
        )
        config = Config.load(tmp_path / "config.json")
        config.add_profile("a", backend="direct-pgr", title="A")
        config.save()
        monkeypatch.setattr(MainWindow, "_close_window_for_update", lambda self: True)
        monkeypatch.setattr(
            MainWindow, "_quit_app", lambda self: setattr(seen, "quit", seen.quit + 1)
        )
        monkeypatch.setattr(
            MainWindow,
            "_inform_busy_restart",
            lambda self: setattr(seen, "busy", seen.busy + 1),
        )
        win = MainWindow(config)
        made.append(win)
        return win

    yield build, seen
    for win in made:
        win.controller._workers.clear()
        win.close()
        win.deleteLater()


def _wait_done(qtbot, win):
    qtbot.waitUntil(lambda: not win._installing_graphics, timeout=3000)


def test_nothing_is_installed_at_start(qtbot, make_window):
    build, seen = make_window
    win = build()
    qtbot.wait(50)
    assert seen.installs == [] and seen.restarts == [] and seen.quit == 0
    assert not win.graphics_banner.isHidden()
    assert win.graphics_banner.action_button.text() == "Install"


def test_install_runs_off_the_gui_thread_and_waits_for_the_restart_button(qtbot, make_window):
    build, seen = make_window
    win = build()
    win._on_graphics_action()  # Install
    _wait_done(qtbot, win)
    qtbot.wait(50)
    assert seen.installs == [GL64.refs] and seen.threads == [False]
    assert win.graphics_banner.action_button.text() == "Restart Nadare"
    assert seen.restarts == [] and seen.quit == 0
    win._on_graphics_action()  # Restart Nadare
    assert len(seen.restarts) == 1 and seen.quit == 1


def test_a_failed_install_offers_try_again(qtbot, make_window):
    build, seen = make_window
    win = build(result=(False, "offline"))
    win._on_graphics_action()
    _wait_done(qtbot, win)
    assert win.graphics_banner.action_button.text() == "Try again"
    assert seen.restarts == []


def _refusal() -> str:
    """The text a refused Play shows, made the way the launch worker makes it."""
    from nadare.core import friendly
    from nadare.core.backends import BackendError

    try:
        flatpakgl.guard_launch(SimpleNamespace(kind="wine"))
    except BackendError as exc:
        return friendly.user_text(exc)
    raise AssertionError("the launch was not refused")


def test_a_refused_play_shows_the_closed_banner_again(qtbot, make_window):
    build, seen = make_window
    win = build()
    win.graphics_banner.dismissed.emit()  # "Later"
    assert win.graphics_banner.isHidden()
    win._failed_launch("a", _refusal())
    assert not win.graphics_banner.isHidden()
    assert win.graphics_banner.action_button.text() == "Install"


def test_a_refused_play_keeps_the_restart_button(qtbot, make_window):
    build, seen = make_window
    win = build()
    win.controller.launching_profiles = lambda: ["a"]
    win._on_graphics_action()
    _wait_done(qtbot, win)
    win.graphics_banner.dismissed.emit()
    win._failed_launch("a", _refusal())
    assert not win.graphics_banner.isHidden()
    assert win.graphics_banner.action_button.text() == "Restart Nadare"
    win.controller.launching_profiles = lambda: []


def test_another_launch_failure_leaves_a_closed_banner_closed(qtbot, make_window):
    build, seen = make_window
    win = build()
    win.graphics_banner.dismissed.emit()
    win._failed_launch("a", "The game stopped with exit code 1.")
    assert win.graphics_banner.isHidden()


def test_no_graphics_banner_when_all_is_well(qtbot, make_window):
    build, seen = make_window
    win = build(problem=None)
    win._failed_launch("a", "the game crashed")
    assert win.graphics_banner.isHidden()


def test_the_restart_carries_no_marker():
    assert not any(a.startswith("--env=") for a in flatpakgl.restart_argv("/s.sock"))
