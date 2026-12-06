# SPDX-License-Identifier: GPL-3.0-or-later
"""A Wine crash while the launch still waits is reported at once and counts for the runner (#2161).

wineboot can abort at the start of a launch while umu keeps running, so the launch never exits
and the exit-time crash box (#1734) and runner notice (#1733) never fired. A cancel then counted
as a deliberate stop, so nothing was recorded against the runner either.
"""

from __future__ import annotations

import queue
import sys
import threading
import time

import pytest

from nadare.core import runner_failures
from nadare.core.events import Cancel, Cancelled, Event, mask
from nadare.core.winecrash import WineCrash

#: What a broken runner printed at the start of every launch (#2161).
ABORT_LINES = [
    "wine: Call from 00006FFFFFC2B1A9 to unimplemented function "
    "win32u.NtUserSetProcessUIAccessZorder, aborting",
    "0128:err:module:DelayLoadFailureHook failed to delay load shell32.dll.SHGetFolderPathW",
    '0128:err:module:loader_init "user32.dll" failed to initialize, aborting',
    "wine: Unhandled exception: unimplemented function win32u.dll.NtUserSetProcessUIAccessZorder "
    "called in 64-bit code (0x00006fffffc2b1a9).",
]
GAME_DLL_ABORT = (
    "wine: Call from 0000000180001234 to unimplemented function "
    "GameAssembly.dll.il2cpp_thread_attach, aborting"
)
FACTS = {"runner": "DW-Proton-11.0-17", "runner_recommended": True, "runner_default": "DW-Proton"}


def watch(lines):
    result = WineCrash()
    for line in lines:
        result.feed(mask(line))
    return result


# ---- recognising the lines ----------------------------------------------------------------


@pytest.mark.parametrize("line", [ABORT_LINES[0], ABORT_LINES[3]])
def test_unimplemented_runner_export_is_a_damaged_runner(line):
    result = watch([line])
    assert result.detected
    assert result.module == "win32u.dll"
    assert result.missing_export == ("win32u.dll", "NtUserSetProcessUIAccessZorder")
    assert result.runner_damaged


def test_the_whole_abort_names_the_missing_export():
    result = watch(ABORT_LINES)
    assert result.detected and result.runner_damaged
    assert result.module == "win32u.dll"


def test_loader_abort_alone_names_the_dll_but_not_damage():
    result = watch([ABORT_LINES[2]])
    assert result.detected
    assert result.module == "user32.dll"
    assert not result.runner_damaged


def test_a_failed_delay_load_alone_is_not_a_crash():
    result = watch([ABORT_LINES[1]])
    assert not result.detected


def test_an_unimplemented_game_dll_export_is_a_plain_crash():
    result = watch([GAME_DLL_ABORT])
    assert result.detected
    assert result.module == "gameassembly.dll"
    assert not result.runner_damaged


# ---- the game page --------------------------------------------------------------------------


@pytest.fixture
def view(qtbot, monkeypatch):
    from nadare.gui.game_view import GameView
    from nadare.gui.game_view_parts import busy

    monkeypatch.setattr(busy, "_WAITING_CRASH_SETTLE_MS", 50)
    page = GameView()
    qtbot.addWidget(page)
    page.set_profile("g", {"backend": "wine", "title": "G"})
    page.shown = []
    page.choice = "close"
    page._failure_choice = lambda title, message, retry, **kw: (
        page.shown.append((title, message, retry, kw)) or page.choice
    )
    page.actions = []
    page.action_requested.connect(page.actions.append)
    return page


def _start(view, facts=FACTS):
    view.set_busy("launch")
    view.append_event(Event("log", "runner", data=dict(facts)))


def _entry(runner="DW-Proton-11.0-17"):
    from nadare.core import paths

    return runner_failures._load(paths.data_dir() / "runner-failures.json", time.time()).get(runner)


def _stop_and_finish(view, code=143):
    view._busy_op = "stop"
    view.finish("launch", code)


def test_crash_while_waiting_shows_the_box_without_waiting_for_exit(view, qtbot):
    _start(view)
    for line in ABORT_LINES:
        view.append_event(Event("log", mask(line)))
    qtbot.waitUntil(lambda: bool(view.shown), timeout=2000)
    assert view._busy_op == "launch"  # still waiting: nothing has exited
    title, message, retry, options = view.shown[0]
    assert title == "The game crashed"
    assert "win32u.dll" in message and "NtUserSetProcessUIAccessZorder" in message
    assert "runner" in message and "damaged" in message
    assert "DW-Proton-11.0-17" in message
    assert retry is False
    assert options.get("redownload") is True
    entry = _entry()
    assert entry and "g" in entry["games"] and entry["verify_needed"] is True


def test_cancel_after_a_shown_crash_keeps_it_and_shows_no_second_box(view, qtbot):
    _start(view)
    for line in ABORT_LINES:
        view.append_event(Event("log", mask(line)))
    qtbot.waitUntil(lambda: bool(view.shown), timeout=2000)
    _stop_and_finish(view)
    assert len(view.shown) == 1
    assert _entry()["verify_needed"] is True


def test_cancel_before_the_box_still_records_the_crash(view, qtbot):
    _start(view)
    for line in ABORT_LINES:
        view.append_event(Event("log", mask(line)))
    _stop_and_finish(view)  # before the settle timer fired
    qtbot.wait(150)
    assert view.shown == []  # the user stopped it: no box, but the crash counts
    entry = _entry()
    assert entry and "g" in entry["games"] and entry["verify_needed"] is True


def test_a_game_dll_crash_gets_the_plain_wording(view, qtbot):
    _start(view)
    view.append_event(Event("log", GAME_DLL_ABORT))
    qtbot.waitUntil(lambda: bool(view.shown), timeout=2000)
    _title, message, _retry, options = view.shown[0]
    assert "The game crashed inside gameassembly.dll (Wine)" in message
    assert "damaged" not in message
    assert "redownload" not in options


def test_not_recommended_runner_points_at_settings_not_a_download(view, qtbot):
    facts = {"runner": "GE-Proton10-3", "runner_recommended": False, "runner_default": "DW-Proton"}
    _start(view, facts)
    for line in ABORT_LINES:
        view.append_event(Event("log", mask(line)))
    qtbot.waitUntil(lambda: bool(view.shown), timeout=2000)
    _title, message, _retry, options = view.shown[0]
    assert "damaged" in message and "GE-Proton10-3" in message
    assert options == {"settings": True}


def test_download_again_asks_for_a_fresh_runner_and_stops_the_launch(view, qtbot):
    view.choice = "redownload"
    _start(view)
    for line in ABORT_LINES:
        view.append_event(Event("log", mask(line)))
    qtbot.waitUntil(lambda: bool(view.shown), timeout=2000)
    assert runner_failures.reinstall_requested("DW-Proton-11.0-17")
    assert view.actions == ["stop"]


def test_a_crash_after_the_game_started_waits_for_exit_as_before(view, qtbot):
    _start(view)
    view.append_event(Event("game_running", "G is running"))
    for line in ABORT_LINES:
        view.append_event(Event("log", mask(line)))
    qtbot.wait(150)
    assert view.shown == []
    _stop_and_finish(view)
    assert view.shown == []
    assert _entry() is None  # a stop of a running game is neutral (#1733)


def test_no_crash_lines_change_nothing(view, qtbot):
    _start(view)
    view.append_event(Event("log", "INFO: steamrt4 is up to date"))
    qtbot.wait(150)
    _stop_and_finish(view)
    assert view.shown == [] and _entry() is None


# ---- a fake umu that crashes and keeps running ------------------------------------------------


_FAKE_UMU = (
    "import sys, time\nfor line in sys.argv[1:]:\n    print(line, flush=True)\ntime.sleep(60)\n"
)


def _pump_until(view, qtbot, events: queue.Queue, done, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            while True:
                view.append_event(events.get_nowait())
        except queue.Empty:
            pass
        if done():
            return True
        qtbot.wait(20)
    return False


def _run_wine_stream(events, cancel, outcome):
    from nadare.backends.wine import stream

    try:
        stream(
            [sys.executable, "-c", _FAKE_UMU, *ABORT_LINES],
            {},
            on_line=lambda line: events.put(Event("log", mask(line))),
            cancel=cancel,
            stop_wine=False,
        )
        outcome.append("exited")
    except Cancelled:
        outcome.append("cancelled")


def _run_czn_stream(tmp_path, events, cancel, outcome):
    from _backend_helpers import make_context

    from nadare.backends.czn.backend import CznBackend

    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    backend.ctx.emit = events.put
    backend.ctx.cancel = cancel
    backend.stop = lambda: None  # no game to stop; the child is killed by the cancel itself
    backend._game_processes = lambda: False
    try:
        with backend._activity_label("Starting the game"):
            backend._stream(
                [sys.executable, "-c", _FAKE_UMU, *ABORT_LINES],
                {},
                kill_game=True,
                beat_as_log=True,
            )
        outcome.append("exited")
    except Cancelled:
        outcome.append("cancelled")


@pytest.mark.parametrize("path", ["wine", "czn"])
def test_fake_umu_crash_is_reported_while_it_runs_then_cancels_cleanly(view, qtbot, tmp_path, path):
    events: queue.Queue = queue.Queue()
    cancel = Cancel()
    outcome: list[str] = []
    target = (
        (lambda: _run_wine_stream(events, cancel, outcome))
        if path == "wine"
        else (lambda: _run_czn_stream(tmp_path, events, cancel, outcome))
    )
    _start(view)
    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    assert _pump_until(view, qtbot, events, lambda: bool(view.shown))
    assert worker.is_alive() and outcome == []  # reported while the fake umu still runs
    cancel.cancel()
    worker.join(timeout=10)
    assert not worker.is_alive() and outcome == ["cancelled"]
    _stop_and_finish(view)
    assert len(view.shown) == 1
    assert _entry()["verify_needed"] is True


# ---- the log keeps the export name; Download runner again ------------------------------------


def test_mask_keeps_a_wine_export_name_but_still_masks_tokens():
    assert "win32u.NtUserSetProcessUIAccessZorder" in mask(ABORT_LINES[0])
    assert "shell32.dll.SHGetFolderPathW" in mask(ABORT_LINES[1])
    secret = "Zx9" * 12
    assert secret not in mask(f"token {secret}")
    assert secret not in mask(f"unimplemented function {secret}")  # no dll before it


TAG = "dwproton-11.0-17"


@pytest.fixture
def pinned(tmp_path, monkeypatch):
    from runner_layout import make_runner

    from nadare.core import runners

    folder = tmp_path / "runners"
    folder.mkdir()
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: folder)
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    tree = make_runner(folder / f"{TAG}-x86_64", version=f"1794581887 {TAG}")
    calls: list[dict] = []

    def install(runner_id, **kw):
        calls.append({"runner": runner_id, **kw})
        return tree

    monkeypatch.setattr(runners, "install", install)
    return tree, calls


def test_ensure_pinned_downloads_again_when_asked(pinned):
    from nadare.core import runners

    tree, calls = pinned
    assert runners.ensure_pinned("dwproton") == tree and calls == []
    runner_failures.request_reinstall(TAG)
    events: list[Event] = []
    assert runners.ensure_pinned("dwproton", emit=events.append) == tree
    assert [c.get("force") for c in calls] == [True]
    assert any("downloading it again" in e.message for e in events)


def test_czn_downloads_its_pinned_runner_again_when_asked(pinned, tmp_path):
    from _backend_helpers import make_context

    from nadare.backends.czn.backend import CznBackend

    tree, calls = pinned
    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    assert backend._pinned_runner("dwproton") == tree and calls == []
    runner_failures.request_reinstall(TAG)
    assert backend._pinned_runner("dwproton") == tree
    assert [c.get("force") for c in calls] == [True]


def test_a_failed_delay_load_before_a_page_fault_is_not_a_damaged_runner():
    result = watch(
        [
            ABORT_LINES[1],
            "wine: Unhandled page fault on read access to 000000000000036E at address "
            "0000000180001234 (thread 0024), starting debugger...",
            "PE\t0000000180000000-0000000180100000\tDeferred        gameassembly.dll",
        ]
    )
    assert result.detected and not result.runner_damaged
    assert result.module == "gameassembly.dll"


def _make_launch_window(tmp_path, qtbot, monkeypatch):
    from nadare.core import artwork
    from nadare.core.config import Config
    from nadare.gui.game_view_parts import busy
    from nadare.gui.main_window import MainWindow
    from nadare.gui.workers import BackendController

    monkeypatch.setattr(busy, "_WAITING_CRASH_SETTLE_MS", 50)
    monkeypatch.setattr(artwork, "fetch", lambda *a, **k: None)
    monkeypatch.setattr(BackendController, "start", lambda self, *a, **k: True)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("g", backend="wine", title="G")
    config.save()

    window = MainWindow(config)
    qtbot.addWidget(window)
    shown = []
    window.game._failure_choice = lambda title, message, retry, **kw: (
        shown.append((title, message, retry, kw)) or "close"
    )
    recorded = []
    real_record = runner_failures.record_result

    def spy_record(*a, **k):
        recorded.append((a, k))
        return real_record(*a, **k)

    monkeypatch.setattr(runner_failures, "record_result", spy_record)
    return window, shown, recorded


def test_reopening_game_page_does_not_replay_waiting_crash_2268(tmp_path, qtbot, monkeypatch):
    """Returning to a stalled launch must not replay the crash dialog or double-record (#2268)."""
    window, shown, recorded = _make_launch_window(tmp_path, qtbot, monkeypatch)
    window.open_game("g")
    window._on_busy("g", "launch", True)
    window.controller.backend_event.emit("g", Event("log", "runner", data=dict(FACTS)))
    for line in ABORT_LINES:
        window.controller.backend_event.emit("g", Event("log", mask(line)))
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=2000)
    assert len(recorded) == 1

    window.show_library()
    window.open_game("g")
    qtbot.wait(150)
    assert len(shown) == 1
    assert len(recorded) == 1


def test_new_launch_after_previous_crash_reports_again_2268(tmp_path, qtbot, monkeypatch):
    """Neighbour: a fresh launch after an earlier crash still reports its own crash (#2268)."""
    window, shown, recorded = _make_launch_window(tmp_path, qtbot, monkeypatch)
    window.open_game("g")
    window._on_busy("g", "launch", True)
    window.controller.backend_event.emit("g", Event("log", "runner", data=dict(FACTS)))
    for line in ABORT_LINES:
        window.controller.backend_event.emit("g", Event("log", mask(line)))
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=2000)

    window._on_busy("g", "launch", False)
    window._on_cancelled("g", "launch")

    window._on_busy("g", "launch", True)
    window.show_library()
    window.open_game("g")
    window.controller.backend_event.emit("g", Event("log", "runner", data=dict(FACTS)))
    for line in ABORT_LINES:
        window.controller.backend_event.emit("g", Event("log", mask(line)))
    qtbot.waitUntil(lambda: len(shown) == 2, timeout=2000)
    assert len(recorded) == 2
