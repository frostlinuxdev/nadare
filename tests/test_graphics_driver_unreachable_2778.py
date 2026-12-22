# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A launch that cannot reach the graphics driver says so, and does not blame Wine (#2778)."""

from __future__ import annotations

import pytest
from test_2161_crash_while_waiting import (  # noqa: F401 - view is a fixture
    ABORT_LINES,
    GAME_DLL_ABORT,
    _entry,
    _start,
    view,
    watch,
)

from nadare.core.events import Event, mask

NO_DEVICES = "err:vulkan:init_physical_devices Failed to enumerate physical devices, res -3"
NO_INSTANCE = "err:   DxvkInstance::createInstance: Failed to create Vulkan instance"
#: A driver in Wine's helper process; the game runs on. Logged at every start of some games.
HELPER_ABORT = (
    "wine: Call from 00006FFFFFC2B1A9 to unimplemented function "
    "ntoskrnl.exe.InbvAcquireDisplayOwnership, aborting"
)


def _run(view, lines, code, *, seconds=5.0, sandbox=False):  # noqa: F811
    _start(view)
    view.append_event(Event("step", "Starting the game", data={"sandbox": sandbox}))
    for line in lines:
        view.append_event(Event("log", mask(line)))
    view._started_at -= seconds
    view._last_step_at -= seconds
    view.finish("launch", code)


@pytest.mark.parametrize("line", [NO_DEVICES, NO_INSTANCE])
def test_the_vulkan_lines_are_recognised_and_are_no_wine_crash(line):
    result = watch([line])
    assert result.no_graphics_driver and not result.detected


def test_a_driver_abort_in_the_helper_process_is_no_crash_of_the_game():
    assert not watch([HELPER_ABORT]).detected
    assert watch([HELPER_ABORT, GAME_DLL_ABORT]).module == "gameassembly.dll"


@pytest.mark.parametrize("lines", [[NO_DEVICES, NO_INSTANCE], [HELPER_ABORT, NO_DEVICES],
                                   [NO_DEVICES, GAME_DLL_ABORT]])
@pytest.mark.parametrize("seconds", [5.0, 60.0])
def test_the_box_names_the_driver_and_spares_the_runner(view, lines, seconds):  # noqa: F811
    _run(view, lines, 3, seconds=seconds)
    assert len(view.shown) == 1
    _title, message, _retry, options = view.shown[0]
    assert "graphics driver" in message and "Restart your PC" in message
    assert "(Wine)" not in message and "runner" not in message and "Sandbox" not in message
    assert not options.get("settings") and not options.get("redownload")
    assert _entry() is None


def test_a_sandboxed_game_also_gets_the_sandbox_hint(view):  # noqa: F811
    _run(view, [NO_DEVICES], 3, sandbox=True)
    assert "Sandbox" in view.shown[0][1]


def test_a_crash_while_the_launch_waits_names_the_driver_too(view, qtbot):  # noqa: F811
    _start(view)
    for line in [NO_DEVICES, *ABORT_LINES]:
        view.append_event(Event("log", mask(line)))
    qtbot.waitUntil(lambda: bool(view.shown), timeout=2000)
    assert "graphics driver" in view.shown[0][1]
    assert "redownload" not in view.shown[0][3]
    assert _entry() is None


@pytest.mark.parametrize(("lines", "code", "seconds"), [
    ([HELPER_ABORT], 0, 60.0),
    ([HELPER_ABORT], 1, 1200.0),  # many games exit non-zero on quit
    ([NO_DEVICES], 0, 60.0),
    ([NO_DEVICES], 1, 1200.0),  # a launcher without Vulkan, then a long session
])
def test_a_session_that_ran_gets_no_box(view, lines, code, seconds):  # noqa: F811
    _run(view, lines, code, seconds=seconds)
    assert view.shown == []


def test_a_stop_gets_no_box_and_counts_nothing(view):  # noqa: F811
    _start(view)
    view.append_event(Event("log", NO_DEVICES))
    view._busy_op = "stop"
    view.finish("launch", 143)
    assert view.shown == [] and _entry() is None


def test_the_kernel32_stop_of_an_old_runner_is_not_the_driver(view):  # noqa: F811
    _run(view, [NO_DEVICES, HELPER_ABORT], 222)
    assert "graphics driver" not in view.shown[0][1]


def test_a_real_wine_crash_reads_as_before(view):  # noqa: F811
    _run(view, [GAME_DLL_ABORT], 3)
    assert "The game crashed inside gameassembly.dll (Wine), exit code 3" in view.shown[0][1]
    assert _entry() is not None
