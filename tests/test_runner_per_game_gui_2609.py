# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811
"""#2609 in the window: the question before Play, the notice, the repeated check, Settings."""
from __future__ import annotations

import types

import pytest
from PyQt6.QtWidgets import QMessageBox
from test_runner_manifest import (  # noqa: F401 - ``feed`` is a fixture
    NEW,
    OLD,
    _row,
    feed,
    make_runner,
)

from nadare.core import runnerindex, runners
from nadare.core.config import Config
from nadare.gui.main_window_parts import cleanup, confirm
from nadare.gui.settings_parts import extras, options

KIND = "direct-wuwa"
NEWER = "dwproton-11.0-24"


@pytest.fixture
def window(feed, tmp_path, monkeypatch, qapp):
    """The Play question on a real config, with the message box answered by ``answer``."""
    monkeypatch.delenv("NADARE_ASSUME_NOTICES", raising=False)
    feed["doc"].setdefault("games", {})[KIND] = {"dwproton": _row(NEWER)}
    feed["refresh"]()
    build = make_runner(NEW)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("wuwa", backend=KIND)
    config.profiles["wuwa"]["runner"] = str(build)
    config.save()

    class Window(confirm.ConfirmMixin):
        _game_title = staticmethod(lambda profile: "Wuthering Waves")

    win = Window()
    win.config = config
    win.asked = []
    win.answer = "Play anyway"
    monkeypatch.setattr(confirm, "QMessageBox", _box(win))
    return win


def _box(win):
    class Box:
        Icon, ButtonRole, StandardButton = (
            QMessageBox.Icon, QMessageBox.ButtonRole, QMessageBox.StandardButton)
        critical = staticmethod(lambda *args: win.asked.append(args[2]))

        def __init__(self, _parent):
            self.buttons = {}

        def addButton(self, what, _role=None):  # noqa: N802
            return self.buttons.setdefault(what if isinstance(what, str) else "Cancel", object())

        def setText(self, text):  # noqa: N802
            win.asked.append(text)

        def clickedButton(self):  # noqa: N802
            return self.buttons[win.answer]

        def __getattr__(self, _name):
            return lambda *args: None

    return Box


def test_play_anyway_keeps_the_choice_and_asks_once(window):
    before = dict(window.config.profiles["wuwa"])
    assert window._confirm_runner("wuwa") is True
    assert window._confirm_runner("wuwa") is True
    assert len(window.asked) == 1 and NEW in window.asked[0]
    assert window.config.profiles["wuwa"] == before


def test_cancel_starts_nothing_and_changes_nothing(window):
    window.answer = "Cancel"
    before = dict(window.config.profiles["wuwa"])
    assert window._confirm_runner("wuwa") is False
    assert window.config.profiles["wuwa"] == before


def test_switching_saves_the_default_and_plays(window):
    window.answer = "Use recommended runner"
    assert window._confirm_runner("wuwa") is True
    saved = Config.load(window.config.path).profiles["wuwa"]
    assert not runners.profile_runner_value(saved)


def test_a_failed_save_keeps_the_choice_and_does_not_play(window, monkeypatch):
    window.answer = "Use recommended runner"
    before = dict(window.config.profiles["wuwa"])

    def fail(*_args, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(window.config, "save", fail)
    assert window._confirm_runner("wuwa") is False
    assert window.config.profiles["wuwa"] == before
    assert "disk full" in window.asked[-1]


def test_a_game_on_the_default_is_not_asked(window):
    window.config.profiles["wuwa"].pop("runner")
    assert window._confirm_runner("wuwa") is True
    assert window.asked == []


def test_the_question_follows_the_update_check(window, monkeypatch):
    order = []
    for name in ("_confirm_hold", "_confirm_unofficial", "_play_current", "_confirm_runner"):
        monkeypatch.setattr(window, name, lambda _p, name=name: order.append(name) or True,
                            raising=False)
    monkeypatch.setattr(window, "_needs_notice", lambda _p: False, raising=False)
    assert window._confirm_action("wuwa", "launch") is True
    assert order[-2:] == ["_play_current", "_confirm_runner"]


def test_the_notice_names_the_game_and_only_for_its_players():
    change = runnerindex.Change("dwproton", OLD, NEWER, False, KIND)
    text = cleanup.runner_pin_text(change, {"My WuWa": {"backend": KIND}, "x": {"backend": "wine"}})
    assert "My WuWa" in text and NEWER in text
    assert cleanup.runner_pin_text(change, {"x": {"backend": "wine"}}) == ""


def test_a_change_for_a_game_the_player_lacks_shows_no_banner():
    shown = []
    win = types.SimpleNamespace(
        config=types.SimpleNamespace(profiles_copy=lambda: {"x": {"backend": "wine"}}),
        runner_banner=types.SimpleNamespace(show_message=lambda *a: shown.append(a)),
    )
    change = runnerindex.Change("dwproton", OLD, NEWER, True, KIND)
    cleanup.CleanupMixin._show_runner_pin_updated(win, [change])
    assert shown == []


@pytest.mark.parametrize(
    "due,playing,exiting,expected",
    [(True, False, False, 1), (False, False, False, 0), (True, True, False, 0),
     (True, False, True, 0)],
)
def test_an_open_window_checks_again(monkeypatch, due, playing, exiting, expected):
    timers, fetched = [], []

    class Window(cleanup.CleanupMixin):
        _auto_playing = staticmethod(lambda: playing)
        _auto_exiting = staticmethod(lambda: exiting)
        _startup_timer = staticmethod(lambda delay, callback: timers.append((delay, callback)))
        _start_runner_prefetch = staticmethod(lambda: fetched.append(1))

    monkeypatch.setattr(runnerindex, "due", lambda: due)
    win = Window()
    win._schedule_runner_recheck()
    delay, callback = timers.pop()
    assert delay == cleanup.RUNNER_RECHECK_MS
    callback()
    assert len(fetched) == expected
    assert len(timers) == 1  # and once more after the next interval


def test_settings_offer_the_game_build_as_the_default(window):
    from nadare.core import gamerunner

    pin = gamerunner.pin_args({"backend": KIND}, "dwproton")
    entries = extras.discover_runners(KIND, **pin)
    assert entries[0] == (f"Default · recommended ({NEWER})", "")
    assert any(label.startswith(f"{NEW}-x86_64 · tested") for label, _value in entries)
    assert extras.discover_runners("direct-genshin")[0][0] == f"Default · recommended ({NEW})"


@pytest.mark.parametrize("built,refused", [(NEWER, False), (NEW, False), (None, True)])
def test_a_typed_family_is_accepted_with_only_the_game_build_installed(
        feed, monkeypatch, built, refused):
    """The game's own build is enough; the shared one still is (Play then fetches the other)."""
    feed["doc"].setdefault("games", {})[KIND] = {"dwproton": _row(NEWER)}
    feed["refresh"]()
    if built:
        make_runner(built)
    shown = []
    page = types.SimpleNamespace(
        runner=types.SimpleNamespace(setFocus=lambda: None),
        _runner_profile=lambda: {"backend": KIND},
        _backend_options=lambda _kind: [],
    )
    monkeypatch.setattr(options.QMessageBox, "warning", lambda *args: shown.append(args))
    assert options.OptionsMixin._refuse_broken_values(page, KIND, "dwproton", -1) is refused
    assert bool(shown) is refused


@pytest.mark.parametrize("answer, started", [("Cancel", []), ("Play anyway", ["wuwa"])])
def test_play_from_the_library_and_the_rail_asks_too(window, monkeypatch, answer, started):
    """The cards, Continue playing and a double click in the rail all start games here."""
    ran, opened = [], []
    window.answer = answer
    window._busy = {}
    window.controller = types.SimpleNamespace(is_paused=lambda profile: False)
    window._snapshot = lambda profile: {"status": None}
    window._confirm_action = lambda profile, operation: window._confirm_runner(profile)
    window._start = lambda profile, operation: ran.append(profile)
    window.open_game = opened.append
    monkeypatch.setattr(confirm, "primary_operation", lambda status: "launch")
    window._library_play("wuwa")
    assert ran == started and opened == started


def test_a_narrow_runner_box_shows_the_start_of_its_text(qapp, tmp_path):
    from nadare.gui.settings import SettingsPage

    config = Config.load(tmp_path / "narrow.json")
    config.add_profile("g", backend=KIND, title="G")
    page = SettingsPage()
    page.load(config, "g")
    assert page.runner.currentText()
    assert page.runner.lineEdit().cursorPosition() == 0
    page.deleteLater()


# ---- another family, and the check before Play ---------------------------------------------


@pytest.fixture
def playable(window, monkeypatch):
    """``window`` with the other questions before Play answered."""
    for name in ("_confirm_hold", "_confirm_unofficial", "_play_current"):
        monkeypatch.setattr(window, name, lambda _p: True, raising=False)
    window._needs_notice = lambda _p: False
    window._auto_exiting = lambda: False
    window.told = []
    window._show_runner_pin_updated = window.told.append
    window._startup_timer = lambda _ms, callback: None
    window.waits = []

    def wait(_profile, done):
        window.waits.append(done)
        return done.wait(5)

    window._wait_before_play = wait
    return window


def test_a_game_on_another_family_is_asked_and_can_switch(window, feed):
    feed["tick"]()
    feed["doc"]["epoch"] += 1
    feed["doc"]["games"][KIND]["dwproton"]["needs_family"] = True
    feed["refresh"]()
    window.config.profiles["wuwa"]["runner"] = "GE-Proton10-1"
    assert window._confirm_runner("wuwa") is True  # Play anyway
    assert window._confirm_runner("wuwa") is True
    assert len(window.asked) == 1 and "GE-Proton10-1" in window.asked[0]
    window._old_runner_accepted.clear()
    window.answer = "Use recommended runner"
    assert window._confirm_runner("wuwa") is True
    assert not runners.profile_runner_value(window.config.profiles["wuwa"])


def test_a_game_on_another_family_is_not_asked_without_the_flag(window):
    window.config.profiles["wuwa"]["runner"] = "GE-Proton10-1"
    assert window._confirm_runner("wuwa") is True
    assert window.asked == []


def test_play_reads_a_due_bump_before_it_asks_about_the_runner(playable, feed):
    feed["tick"]()
    feed["doc"]["epoch"] += 1
    newest = "dwproton-11.0-26"
    feed["doc"]["games"][KIND]["dwproton"] = _row(newest)
    playable.answer = "Cancel"
    asked = []
    playable._confirm_runner = lambda _p: asked.append(
        runnerindex.game_rows()[KIND]["dwproton"]["tag"]) or True
    assert playable._confirm_action("wuwa", "launch") is True
    assert asked == [newest]
    assert [change.tag for change in playable.told[0]] == [newest]


def test_play_does_not_check_again_while_the_answer_is_fresh(playable, feed):
    calls = len(feed["calls"])
    assert playable._confirm_action("wuwa", "launch") is True
    assert len(feed["calls"]) == calls and playable.waits == []


def test_play_checks_nothing_with_update_checks_off(playable, feed):
    feed["tick"]()
    playable.config.data["check_updates"] = False
    calls = len(feed["calls"])
    assert playable._confirm_action("wuwa", "launch") is True
    assert len(feed["calls"]) == calls


@pytest.mark.parametrize("in_time", [True, False])
def test_play_goes_on_offline_or_after_a_slow_check(playable, feed, in_time):
    feed["tick"]()
    feed["error"] = OSError("offline")
    if not in_time:
        playable._wait_before_play = lambda _p, done: False
    assert playable._confirm_action("wuwa", "launch") is True
    assert playable.told == []


def test_a_window_that_closes_during_the_check_starts_nothing(playable, feed):
    feed["tick"]()
    playable._auto_exiting = lambda: True
    assert playable._confirm_action("wuwa", "launch") is False


def test_the_wait_before_play_ends_by_itself(qapp, monkeypatch):
    import threading

    from PyQt6.QtWidgets import QWidget

    class Window(confirm.ConfirmMixin, QWidget):
        _game_title = staticmethod(lambda profile: "Wuthering Waves")

    monkeypatch.setattr(confirm, "PLAY_CHECK_MS", 60)
    win = Window()
    done = threading.Event()
    assert win._wait_before_play("wuwa", done) is False
    done.set()
    assert win._wait_before_play("wuwa", done) is True
    win.deleteLater()


def test_settings_say_which_family_the_game_needs(window, feed, qapp):
    from nadare.gui.settings import SettingsPage

    feed["tick"]()
    feed["doc"]["epoch"] += 1
    feed["doc"]["games"][KIND]["dwproton"]["needs_family"] = True
    feed["refresh"]()
    window.config.profiles["wuwa"]["runner"] = str(make_runner("GE-Proton10-1"))
    page = SettingsPage()
    try:
        page.load(window.config, "wuwa")
        assert not page.runner_behind.isHidden() and NEWER in page.runner_behind.text()
        page.runner.setCurrentIndex(page.runner.findData(""))
        assert page.runner_behind.isHidden()
    finally:
        page.deleteLater()
