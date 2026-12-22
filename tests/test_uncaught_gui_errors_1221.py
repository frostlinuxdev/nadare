# SPDX-License-Identifier: GPL-3.0-or-later
"""An error in one window action must not end the launcher.

PyQt6 aborts the process when a slot raises and ``sys.excepthook`` is Python's own: running
downloads and the worker that watches a game went with it.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading

import pytest

from nadare import gui
from nadare.core.backends import Status
from nadare.core.config import Config

_SLOT_RAISES = """
import sys
from PyQt6.QtCore import QCoreApplication, QTimer
{setup}
app = QCoreApplication([])
def broken():
    raise ValueError("slot failed")
QTimer.singleShot(0, broken)
QTimer.singleShot(50, lambda: (print("still running", flush=True), app.quit()))
sys.exit(app.exec())
"""


def _run_slot(setup: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _SLOT_RAISES.format(setup=setup)],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )


def test_a_slot_error_is_logged_and_the_loop_goes_on():
    done = _run_slot("from nadare import gui; gui._install_error_hook(lambda: None)")
    assert done.returncode == 0, done.stderr
    assert "still running" in done.stdout
    assert "slot failed" in done.stderr


def _raise_into_hook(error: BaseException) -> None:
    try:
        raise error
    except BaseException as exc:  # noqa: BLE001 - handed to the hook as Qt does
        sys.excepthook(type(exc), exc, exc.__traceback__)


@pytest.fixture
def hook(monkeypatch):
    """Install the hook over a recording one; pytest's own is put back afterwards."""
    earlier: list = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: earlier.append(args[0]))
    reported: list = []
    gui._install_error_hook(lambda: reported.append(threading.current_thread()))
    return earlier, reported


def test_hook_logs_the_traceback_and_tells_the_window(hook, caplog):
    earlier, reported = hook
    with caplog.at_level(logging.ERROR, logger="nadare.gui"):
        _raise_into_hook(ValueError("slot failed"))
    record = caplog.records[-1]
    assert record.exc_info[0] is ValueError
    assert reported == [threading.current_thread()]
    assert earlier == [ValueError]


def test_hook_leaves_the_window_alone_off_the_main_thread(hook):
    _earlier, reported = hook
    thread = threading.Thread(target=_raise_into_hook, args=(ValueError("worker"),))
    thread.start()
    thread.join()
    assert reported == []


def test_hook_survives_a_window_that_is_gone(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", lambda *args: None)

    def gone() -> None:
        raise RuntimeError("wrapped C/C++ object has been deleted")

    gui._install_error_hook(gone)
    _raise_into_hook(ValueError("late"))


def test_keyboard_interrupt_keeps_its_usual_handling(hook):
    earlier, reported = hook
    _raise_into_hook(KeyboardInterrupt())
    assert earlier == [KeyboardInterrupt]
    assert reported == []


def test_gui_run_has_the_hook_while_the_loop_runs(tmp_path, monkeypatch):
    from nadare.core import imagecodec
    from nadare.core import logging as nadare_logging
    from nadare.gui import workers

    seen: list = []

    class App:
        def exec(self) -> int:
            seen.append(sys.excepthook)
            return 0

    class Window:
        controller = None

        def deleteLater(self) -> None:  # noqa: N802 - Qt naming
            pass

    def usual(*_args) -> None:
        pass

    monkeypatch.setattr(sys, "excepthook", usual)
    monkeypatch.setattr(nadare_logging, "install_stack_dump", lambda: None)
    monkeypatch.setattr(gui, "_application", App)
    monkeypatch.setattr(gui, "open_window", lambda *a, **k: Window())
    monkeypatch.setattr(gui, "_install_signal_handlers", lambda _w: {})
    monkeypatch.setattr(workers, "wait_detached", lambda _ms: True)
    monkeypatch.setattr(imagecodec, "close", lambda: True)
    config = Config.load(tmp_path / "config.json")
    config.data["lock_to_single_instance"] = False
    assert gui.run(config=config) == 0
    assert seen and seen[0] is not usual
    assert sys.excepthook is usual


@pytest.fixture
def window(tmp_path, qtbot, monkeypatch):
    from nadare.gui.main_window import MainWindow

    config = Config.load(tmp_path / "config.json")
    config.data.update(check_updates=False, check_notices=False)
    config.add_profile("g", backend="wine", title="Game")
    window = MainWindow(config)
    qtbot.addWidget(window)
    monkeypatch.setattr(window.controller, "start", lambda *a, **kw: True)
    window.open_game("g")
    yield window
    monkeypatch.undo()
    window.close()


def _full_disk(config: Config, monkeypatch) -> None:
    def save(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config, "save", save)


def test_a_full_disk_does_not_hide_that_the_game_runs(window, monkeypatch):
    window._on_result("g", "status", Status("installed"))
    _full_disk(window.config, monkeypatch)
    window._on_result("g", "status", Status("installed", running=True))
    assert window._snapshot("g")["status"].running is True
    assert window.config.profiles["g"]["last_played"]


def test_a_favourite_that_cannot_be_saved_is_undone_and_said(window, monkeypatch):
    _full_disk(window.config, monkeypatch)
    window._on_favourite_toggled("g", True)
    assert not window.config.profiles["g"].get("favourite")
    assert "No space left" in window.side_status.text()
