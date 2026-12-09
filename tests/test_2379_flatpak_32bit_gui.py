# SPDX-License-Identifier: GPL-3.0-or-later
"""#2379: inside the Flatpak, the missing 32-bit parts are installed at start, unasked.

Flatpak looks for an app's extensions only in the app's own remote, so an update never
brings ``Compat.i386`` or ``GL32.default``. Nadare installs them itself once per start, with
the banner showing progress, and restarts when nothing runs. A failed install leaves the
usual Install / Try again banner. A refused Play shows the banner again (#2379 part 2).
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from nadare.core import flatpakgl, sandbox

REFS = ("org.freedesktop.Platform.Compat.i386//26.08",)
BAD = flatpakgl.GlCheck(False, "The Flatpak's 32-bit system libraries are missing.", "x", REFS)


@pytest.fixture
def make_window(qtbot, tmp_path, monkeypatch):
    from nadare.core import artwork
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    monkeypatch.setattr(artwork, "fetch", lambda *args, **kwargs: None)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.delenv(flatpakgl.AUTO_RESTART_ENV, raising=False)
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
        monkeypatch.setattr(
            flatpakgl,
            "restart_nadare",
            lambda sock, **k: seen.restarts.append(k.get("auto", False)) or True,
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


def test_missing_parts_are_installed_at_start_then_nadare_restarts(qtbot, make_window):
    build, seen = make_window
    win = build()
    _wait_done(qtbot, win)
    assert seen.installs == [REFS]
    assert seen.threads == [False]  # never on the GUI thread
    assert seen.restarts == [True] and seen.quit == 1  # the auto restart is marked


def test_the_banner_shows_progress_while_installing(qtbot, make_window):
    build, seen = make_window
    gate = threading.Event()
    win = build(gate=gate)
    try:
        assert win._installing_graphics
        assert not win.graphics_banner.isHidden()
        assert "Installing" in win.graphics_banner.message_label.text()
        assert not win.graphics_banner.action_button.isEnabled()
    finally:
        gate.set()
    _wait_done(qtbot, win)


def test_offline_falls_back_to_the_try_again_banner_without_a_retry(qtbot, make_window):
    build, seen = make_window
    win = build(result=(False, "The packages could not be installed: offline."))
    _wait_done(qtbot, win)
    qtbot.wait(50)
    assert seen.installs == [REFS]  # one attempt per start, no loop
    assert seen.restarts == [] and seen.quit == 0
    assert win.graphics_banner.action_button.text() == "Try again"
    assert "offline" in win.graphics_banner.message_label.text()
    assert win._graphics_refs == REFS
    # Try again is still the user's button, and it does not restart by itself.
    win._on_graphics_action()
    _wait_done(qtbot, win)
    assert seen.installs == [REFS, REFS] and seen.restarts == []


def test_a_failed_nvidia_package_is_no_error_dialog(qtbot, make_window, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    shown = []
    for name in ("critical", "warning", "information"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: shown.append(a))
    nvidia = flatpakgl.GlCheck(
        False, "NVIDIA ...", "x", ("org.freedesktop.Platform.GL32.nvidia-999-1-2",)
    )
    build, seen = make_window
    win = build(problem=nvidia, result=(False, "The packages could not be installed: no."))
    _wait_done(qtbot, win)
    assert shown == [] and win.graphics_banner.action_button.text() == "Try again"


def test_nothing_is_installed_when_the_parts_are_present(qtbot, make_window):
    build, seen = make_window
    win = build(problem=None)
    qtbot.wait(50)
    assert seen.installs == [] and seen.restarts == []
    assert win.graphics_banner.isHidden()


def test_nothing_is_installed_outside_the_flatpak(qtbot, make_window, monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    build, seen = make_window
    build()
    qtbot.wait(50)
    assert seen.installs == []


def test_no_second_attempt_after_an_automatic_restart(qtbot, make_window, monkeypatch):
    """Still missing after the automatic restart: the banner, never a restart loop."""
    monkeypatch.setenv(flatpakgl.AUTO_RESTART_ENV, "1")
    build, seen = make_window
    win = build()
    qtbot.wait(50)
    assert seen.installs == [] and seen.restarts == []
    assert win.graphics_banner.action_button.text() == "Install"


@pytest.mark.parametrize("busy", ["mutating", "launching", "remove"])
def test_no_restart_while_a_game_install_or_removal_runs(qtbot, make_window, busy):
    build, seen = make_window
    gate = threading.Event()
    win = build(gate=gate)
    if busy == "mutating":
        win.controller.mutating_profiles = lambda: ["a"]
    elif busy == "launching":
        win.controller.launching_profiles = lambda: ["a"]
    else:
        win._busy["a"] = "remove"
    gate.set()
    _wait_done(qtbot, win)
    qtbot.wait(50)
    assert seen.restarts == [] and seen.quit == 0
    assert seen.busy == 0  # no dialog for a restart nobody asked for
    assert win.graphics_banner.action_button.text() == "Restart Nadare"
    assert not win.graphics_banner.isHidden()
    win.controller.mutating_profiles = lambda: []
    win.controller.launching_profiles = lambda: []
    win._busy.pop("a", None)


# ---------------------------------------------------------------------------
# Part 2: a refused Play shows the banner again
# ---------------------------------------------------------------------------
def _refusal() -> str:
    """The text a refused Play shows, made the way the launch worker makes it."""
    from nadare.core import friendly
    from nadare.core.backends import BackendError

    try:
        flatpakgl.guard_launch(SimpleNamespace(kind="wine"))
    except BackendError as exc:
        return friendly.user_text(exc)
    raise AssertionError("the launch was not refused")


def test_a_refused_play_shows_the_closed_banner_again(qtbot, make_window, monkeypatch):
    monkeypatch.setenv(flatpakgl.AUTO_RESTART_ENV, "1")  # no auto-install in this test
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
    _wait_done(qtbot, win)
    win.graphics_banner.dismissed.emit()
    win._failed_launch("a", _refusal())
    assert not win.graphics_banner.isHidden()
    assert win.graphics_banner.action_button.text() == "Restart Nadare"
    win.controller.launching_profiles = lambda: []


def test_another_launch_failure_leaves_a_closed_banner_closed(qtbot, make_window, monkeypatch):
    monkeypatch.setenv(flatpakgl.AUTO_RESTART_ENV, "1")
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


def test_a_manual_install_still_waits_for_the_restart_button(qtbot, make_window):
    """Only the start-up install restarts by itself; Try again leaves the choice to the user."""
    build, seen = make_window
    win = build(result=[(False, "offline"), (True, "Installed.")])
    _wait_done(qtbot, win)
    win._on_graphics_action()  # Try again
    _wait_done(qtbot, win)
    qtbot.wait(50)
    assert win.graphics_banner.action_button.text() == "Restart Nadare"
    assert seen.restarts == [] and seen.quit == 0


def test_the_automatic_restart_is_marked_so_the_next_start_does_not_loop():
    argv = flatpakgl.restart_argv("/s.sock", auto=True)
    assert f"--env={flatpakgl.AUTO_RESTART_ENV}=1" in argv
    assert argv.index(f"--env={flatpakgl.AUTO_RESTART_ENV}=1") < argv.index("/bin/sh")
    assert not any(a.startswith("--env=") for a in flatpakgl.restart_argv("/s.sock"))


# The automatic install runs once per set of missing packages, not once per start: see
# test_2379_auto_install_stamp.py.
OTHER = flatpakgl.GlCheck(
    False, "NVIDIA ...", "x", ("org.freedesktop.Platform.GL32.nvidia-999-1-2",)
)


def test_a_second_start_with_the_same_missing_packages_does_not_restart(qtbot, make_window):
    build, seen = make_window
    first = build()
    _wait_done(qtbot, first)
    assert seen.installs == [REFS] and seen.restarts == [True]
    second = build()  # the next start: the check still reports the same packages
    qtbot.wait(50)
    assert seen.installs == [REFS] and seen.restarts == [True]
    # The banner and its Install button stay: the user can still try by hand.
    assert not second.graphics_banner.isHidden()
    assert second.graphics_banner.action_button.text() == "Install"


def test_new_missing_packages_are_installed_again(qtbot, make_window):
    build, seen = make_window
    _wait_done(qtbot, build())
    _wait_done(qtbot, build(problem=OTHER))
    assert seen.installs == [REFS, OTHER.refs]


def test_a_failed_install_is_tried_again_next_start(qtbot, make_window):
    build, seen = make_window
    _wait_done(qtbot, build(result=(False, "offline")))
    _wait_done(qtbot, build(result=(False, "offline")))
    assert seen.installs == [REFS, REFS] and seen.restarts == []
