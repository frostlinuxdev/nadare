# SPDX-License-Identifier: GPL-3.0-or-later
"""Second round of the GUI audit: Stop ownership, app-only bundle, tray Quit, paused downloads."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtWidgets import QApplication, QFileDialog
except Exception:  # pragma: no cover - optional GUI dependencies
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from test_gui_tray_2256 import _FakeTray, _play, _teardown, _window
from test_offline_pause_1949 import FakeClock, FakeProbe, _make_controller
from test_proc_scan import _pid

from nadare.backends import wine
from nadare.core import artwork, logview
from nadare.core.backends import BackendContext, Status
from nadare.core.config import Config
from nadare.gui import logs_dialog
from nadare.gui.main_window_parts import tray


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_real_art(monkeypatch):
    monkeypatch.setattr(artwork, "fetch", lambda *args, **kwargs: None)


@pytest.fixture
def with_tray(monkeypatch):
    _FakeTray.available = True
    _FakeTray.made = []
    monkeypatch.setattr(tray, "QSystemTrayIcon", _FakeTray)


# ---- Stop only ends this game's processes ------------------------------------


@pytest.fixture
def wine_game(tmp_path, monkeypatch):
    monkeypatch.setattr(wine, "_own_pid", lambda: -1)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    exe = tmp_path / "home" / "Games" / "Mine" / "Launcher.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    config = Config.load(tmp_path / "config.json")

    def make(prefix: Path):
        config.add_profile("mine", backend="wine", prefix=str(prefix), exe_name=str(exe))
        backend = wine.WineBackend(BackendContext("mine", config.profiles["mine"], config))
        proc = tmp_path / "proc"

        def pids() -> list[int]:
            return sorted(wine.scan_pids(backend._patterns(), proc_root=proc))

        return proc, exe, pids

    return make


def test_a_same_named_program_elsewhere_is_not_this_game(tmp_path, wine_game):
    proc, _exe, pids = wine_game(tmp_path / "pfx")
    _pid(proc, 1, ["/another/vendor/Launcher.exe"], {})
    _pid(proc, 2, ["Z:\\another\\vendor\\Launcher.exe"], {})
    _pid(proc, 3, ["C:\\Program Files\\Vendor\\Launcher.exe -tray"], {})
    _pid(proc, 4, ["Launcher.exe"], {})
    assert pids() == []


def test_the_configured_exe_started_directly_is_this_game(tmp_path, wine_game):
    proc, exe, pids = wine_game(tmp_path / "pfx")
    windows = "Z:" + str(exe).replace("/", "\\")
    _pid(proc, 1, [str(exe)], {})
    _pid(proc, 2, [windows], {})
    _pid(proc, 3, [windows.upper() + " -windowed"], {})
    _pid(proc, 4, ["./Launcher.exe"], {})
    (proc / "4" / "cwd").symlink_to(exe.parent)
    assert pids() == [1, 2, 3, 4]


def test_a_linked_game_folder_is_still_this_game(tmp_path, wine_game):
    proc, exe, pids = wine_game(tmp_path / "pfx")
    link = tmp_path / "link"
    link.symlink_to(exe.parent)
    _pid(proc, 1, [str(link / exe.name)], {})
    assert pids() == [1]


def test_wines_default_prefix_needs_no_environment(tmp_path, wine_game):
    """A process that names no prefix runs in ``~/.wine``: it is a game set up there."""
    proc, _exe, pids = wine_game(tmp_path / "home" / ".wine")
    _pid(proc, 1, ["C:\\Games\\Launcher.exe"], {})
    assert pids() == [1]


# ---- the app-only bundle holds no game logs ------------------------------------


def _logs(tmp_path: Path) -> Path:
    logs = tmp_path / "logs"
    (logs / "alpha").mkdir(parents=True)
    (logs / "nadare.log").write_text("2026-12-21 12:12:12 INFO startup\n", encoding="utf-8")
    (logs / "alpha-launch.log").write_text("AlphaOnlyMarker\n", encoding="utf-8")
    (logs / "alpha" / "launch-20261221-101010.log").write_text(
        "===== 2026-12-21T10:10:10 launch (alpha) | nadare 0.1.0b43 =====\nAlphaOnlyMarker\n",
        encoding="utf-8",
    )
    return logs


def _bundle_texts(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name).decode("utf-8") for name in zf.namelist()}


def test_the_app_only_bundle_leaves_every_game_out(tmp_path, qapp, monkeypatch):
    dest = tmp_path / "app.zip"
    game = tmp_path / "game"
    game.mkdir()
    (game / "Player.log").write_text("AlphaOnlyMarker\n", encoding="utf-8")
    dialog = logs_dialog.LogsDialog(
        ["alpha"], directory=_logs(tmp_path), follow=False, game_folders={"alpha": (game, None)}
    )
    try:
        combo = dialog.scope_combo
        combo.setCurrentIndex(combo.findData(logs_dialog._SCOPE_APP))
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(dest), ""))
        dialog.zip_btn.click()
    finally:
        dialog.close()
        dialog.deleteLater()
    texts = _bundle_texts(dest)
    assert "raw/nadare.log" in texts and "startup" in texts["timeline.txt"]
    assert not [name for name in texts if "alpha" in name.lower() or "Player" in name]
    assert not [name for name, text in texts.items() if "AlphaOnlyMarker" in text]
    assert "Scope: Nadare only" in texts["README.txt"]


def test_the_all_games_bundle_still_holds_the_games(tmp_path):
    dest = tmp_path / "all.zip"
    logview.diagnostic_bundle(["alpha"], _logs(tmp_path), dest)
    assert [name for name in _bundle_texts(dest) if "alpha" in name]


# ---- Quit from the tray ------------------------------------------------------


def test_quit_with_the_window_hidden_ends_the_program(tmp_path, qapp, with_tray, monkeypatch):
    quits: list[bool] = []
    window = _window(tmp_path, qapp)
    monkeypatch.setattr(window, "_quit_app", lambda: quits.append(True))
    try:
        window._hide_to_tray()
        window._quit_from_tray()
        qapp.processEvents()
        assert window._closing
        assert quits == [True]
    finally:
        _teardown(window, qapp)


def test_a_signal_with_the_window_hidden_ends_the_program(tmp_path, qapp, with_tray, monkeypatch):
    quits: list[bool] = []
    window = _window(tmp_path, qapp)
    monkeypatch.setattr(window, "_quit_app", lambda: quits.append(True))
    try:
        window._hide_to_tray()
        window._quit_after_games = True  # what the SIGTERM path relies on: never kept in the tray
        window._request_close_from_signal()
        qapp.processEvents()
        assert window._closing and quits == [True]
    finally:
        _teardown(window, qapp)


# ---- a download paused by a lost connection ------------------------------------


def _go_offline(controller, clock) -> None:
    for _ in range(3):
        clock.advance(5.0)
        controller.poll_connection()


@pytest.mark.parametrize("end", ["finish_ok", "fail", "cancel"])
def test_a_status_probe_keeps_the_offline_pause(tmp_path, qapp, monkeypatch, end):
    clock = FakeClock(0.0)
    controller, workers = _make_controller(
        tmp_path, monkeypatch, probe=FakeProbe([False] * 3), clock=clock
    )
    try:
        assert controller.start("a", "update")
        controller.set_download_host("a", "cdn.example.com", 443)
        assert controller.start("b", "install") and controller.is_waiting("b")
        _go_offline(controller, clock)
        assert controller.is_offline_paused("a")

        assert controller.start("a", "status")
        getattr(workers["a"], end)()

        assert controller.is_offline_paused("a")
        assert controller.is_waiting("b")
        clock.advance(5.0)
        controller.poll_connection()  # the connection is back
        assert controller.running_operation("a") == "update"
    finally:
        controller._workers.clear()
        controller.shutdown(wait_ms=100)


def test_a_connection_back_before_the_pause_landed_still_resumes(tmp_path, qapp, monkeypatch):
    clock = FakeClock(0.0)
    controller, workers = _make_controller(
        tmp_path, monkeypatch, probe=FakeProbe([False] * 3), clock=clock
    )
    try:
        assert controller.start("a", "update")
        controller.set_download_host("a", "cdn.example.com", 443)
        assert controller.start("b", "install") and controller.is_waiting("b")
        first = workers["a"]
        first.defer_cancel = True
        _go_offline(controller, clock)
        assert first.cancel_calls == 1 and first.running
        clock.advance(5.0)
        controller.poll_connection()  # back while the worker still unwinds

        first.running = False
        controller._on_cancelled("a", "update", first)

        assert controller.running_operation("a") == "update"
        assert workers["a"] is not first
        assert controller.is_waiting("b")
    finally:
        controller._workers.clear()
        controller.shutdown(wait_ms=100)


# ---- a window reopened while a game runs ----------------------------------------


def test_reopening_during_a_game_keeps_paused_and_predownloads(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp)
    window.config.add_profile("pgr", backend="direct-pgr", title="PGR")
    _play(window)
    try:
        window.controller._paused["pgr"] = ("install", None)
        window.close()
        assert window._quit_after_games
        window.show()
        assert not window.controller._closed
        assert not window.predownloads._closed
        assert window.controller.paused_operation("pgr") == "install"
    finally:
        window.controller._paused.clear()
        _teardown(window, qapp)


# ---- a player's own pause beats the pause for a game ------------------------------


@pytest.mark.parametrize("button", ["page", "downloads"])
def test_a_players_pause_survives_the_end_of_a_game(tmp_path, qapp, with_tray, monkeypatch, button):
    window = _window(tmp_path, qapp)
    window.config.add_profile("pgr", backend="direct-pgr", title="PGR")
    resumed: list[str] = []
    monkeypatch.setattr(window.controller, "resume", lambda name: resumed.append(name) or True)
    monkeypatch.setattr(window, "_auto_playing", lambda: False)
    try:
        window._auto_updating().add("pgr")
        window._auto_paused().add("pgr")
        if button == "page":
            window._current_profile = "pgr"
            window._on_resume()
        else:
            window.downloads.resume_requested.emit("pgr")
        assert resumed == ["pgr"]
        window._auto_update_resume_after_play()
        assert resumed == ["pgr"]
    finally:
        _teardown(window, qapp)


# ---- a cancelled update must not leave the old Play button -----------------------


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("operation", ["install", "update", "repair"])
def test_a_cancelled_download_asks_for_the_status_again(
    tmp_path, qapp, with_tray, monkeypatch, operation, current
):
    window = _window(tmp_path, qapp)
    window.config.add_profile("pgr", backend="direct-pgr", title="PGR")
    started: list[tuple[str, str]] = []
    monkeypatch.setattr(
        window, "_start", lambda name, op, *a, **k: started.append((name, op)) or True
    )
    try:
        if current:
            window._current_profile = "pgr"
            window.game.set_profile("pgr", window.config.profiles["pgr"])
            window.game.set_status(Status("update_available", version="1"))
            window.game.set_busy(operation)
        window._on_cancelled("pgr", operation)
        assert started == [("pgr", "status")]
        if current:
            assert not window.game.primary.isEnabled()  # held until the answer lands
            window.game.set_status(Status("update_available", version="1"))
            assert window.game.primary.isEnabled()
    finally:
        _teardown(window, qapp)
