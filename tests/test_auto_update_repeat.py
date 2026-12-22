# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""An automatic download that ended well is not repeated, and a removed game leaves nothing."""

from types import SimpleNamespace

import pytest
from test_auto_update_2375 import _window
from test_auto_update_2375 import window as window

from nadare.core import autoupdate
from nadare.core.backends import Status
from nadare.gui.main_window_parts import autoupdate as part


def _offer(version):
    return Status(state="update_available", version="1.0", data={"latest_version": version})


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(part.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def ready(window, monkeypatch):
    monkeypatch.setattr(window, "_needs_notice", lambda p: False)
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    monkeypatch.setattr(window.controller, "is_busy", lambda p: False)
    return window


def test_an_update_still_offered_after_it_succeeded_is_not_repeated_at_once(clock):
    win = _window(auto_update=True)
    win._snapshots["wuwa"]["status"] = _offer("2.0")
    assert win._maybe_auto_update("wuwa") is True
    win.controller.busy.clear()
    win._auto_update_ended("wuwa")

    assert win._maybe_auto_update("wuwa") is False
    clock[0] += autoupdate.RETRY_AFTER + 1
    assert win._maybe_auto_update("wuwa") is True


def test_the_next_version_does_not_wait_for_the_one_before(clock):
    win = _window(auto_update=True)
    win._snapshots["wuwa"]["status"] = _offer("2.0")
    win._maybe_auto_update("wuwa")
    win.controller.busy.clear()
    win._auto_update_ended("wuwa")

    win._snapshots["wuwa"]["status"] = _offer("2.1")
    assert win._maybe_auto_update("wuwa") is True


def test_a_predownload_that_does_not_become_ready_is_not_repeated(ready, monkeypatch):
    started = []
    monkeypatch.setattr(ready.predownloads, "start", lambda *a: started.append(a) or True)
    monkeypatch.setattr(ready.controller, "start", lambda *a: True)
    ready._snapshot("wuwa")["status"] = Status(
        state="installed", data={"predownload_version": "2"}
    )
    ready._after_status("wuwa")
    ready._on_predownload_succeeded("wuwa", "predownload", 0)
    ready._after_status("wuwa")
    assert len(started) == 1


def test_a_removed_game_leaves_no_automatic_state(ready):
    ready.refresh_library()
    for names in (
        ready._auto_updating(), ready._auto_paused(),
        ready._auto_predownloading(), ready._auto_predownload_paused(),
    ):
        names.add("wuwa")
    ready._auto_update_held_until()["wuwa"] = float("inf")
    data = ready.config.profiles.pop("wuwa")
    ready.refresh_library()
    ready.config.profiles["wuwa"] = data
    ready.refresh_library()

    assert not ready._auto_updating() | ready._auto_paused()
    assert not ready._auto_predownloading() | ready._auto_predownload_paused()
    assert ready._auto_update_held_until() == {}


def test_a_removal_that_keeps_the_entry_also_drops_the_automatic_state(ready, monkeypatch):
    ready._auto_updating().add("wuwa")
    monkeypatch.setattr(ready, "_removal_changed_nothing", lambda result: False)
    ready._on_game_removed("wuwa", SimpleNamespace(warnings=[], profile_kept=True))
    assert "wuwa" in ready.config.profiles
    assert "wuwa" not in ready._auto_updating()
