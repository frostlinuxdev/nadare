# SPDX-License-Identifier: GPL-3.0-or-later
"""Small faults: a restart that cannot start, unlocked saves, leftovers of a failed start."""

from __future__ import annotations

import os
import shlex
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6.QtWidgets")

from _gui_settle import settle  # noqa: E402
from PyQt6.QtCore import QCoreApplication, QThread  # noqa: E402
from PyQt6.QtWidgets import QWidget  # noqa: E402

from nadare.core import (  # noqa: E402
    artwork,
    directdl,
    externalops,
    externalpatch,
    flatpakgl,
    flatpakreport,
    folderproof,
    fstype,
    gamesandbox,
    linkrelay,
    news,
    prefixmove,
    sandbox,
    storage,
)
from nadare.core.config import Config  # noqa: E402
from nadare.core.events import Cancel, Cancelled  # noqa: E402
from nadare.core.sandboxed import SandboxMixin  # noqa: E402
from nadare.gui import workers  # noqa: E402
from nadare.gui.disk_space_panel import DiskSpacePanel  # noqa: E402
from nadare.gui.main_window_parts import banners, cleanup, selfupdate  # noqa: E402
from nadare.gui.settings import SettingsPage  # noqa: E402
from nadare.gui.settings_parts import prefix_tools  # noqa: E402

# ---- Restart Nadare after the graphics packages ---------------------------------------------


def _restart_window(calls):
    return SimpleNamespace(
        _graphics_restart_blocked=lambda: False,
        _close_window_for_update=lambda: calls.append("close") or True,
        _quit_app=lambda: calls.append("quit"),
    )


def test_a_restart_that_cannot_start_leaves_nadare_open(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(flatpakgl, "can_restart", lambda: False)
    monkeypatch.setattr(flatpakgl, "restart_nadare", lambda *_a, **_k: calls.append("restart"))
    monkeypatch.setattr(
        banners.QMessageBox, "warning", lambda _p, _t, text, *_a: calls.append(text)
    )
    banners.BannersMixin._restart_for_graphics(_restart_window(calls))
    assert len(calls) == 1 and "open it again" in calls[0]


def test_a_restart_that_fails_late_says_so(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(flatpakgl, "can_restart", lambda: True)
    monkeypatch.setattr(flatpakgl, "restart_nadare", lambda *_a, **_k: False)
    monkeypatch.setattr(banners.notify, "send", lambda title, body="": calls.append(body))
    banners.BannersMixin._restart_for_graphics(_restart_window(calls))
    assert calls[0] == "close" and "Open it again" in calls[1] and calls[2] == "quit"


# ---- a change to the settings and its save are one step --------------------------------------


class _Config:
    """Notes whether each change and save happened while the settings were locked."""

    def __init__(self, profiles=None):
        self.held = False
        self.unlocked: list[str] = []
        outer = self

        class _Data(dict):
            def __setitem__(self, key, value):
                if not outer.held:
                    outer.unlocked.append(key)
                super().__setitem__(key, value)

        self.data = _Data()
        self.profiles = profiles or {}
        self.saved = 0

    @contextmanager
    def locked(self):
        self.held = True
        try:
            yield
        finally:
            self.held = False

    def save(self):
        if not self.held:
            self.unlocked.append("save")
        self.saved += 1


def _hidden():
    return SimpleNamespace(hide_banner=lambda: None)


@pytest.mark.parametrize("which", ["notice", "update", "broad", "reach", "removed"])
def test_a_remembered_answer_is_saved_under_the_lock(monkeypatch, which):
    from nadare.gui.main_window import MainWindow

    monkeypatch.setattr(cleanup.QMessageBox, "warning", lambda *_a, **_k: None)
    monkeypatch.setattr(cleanup.sandboxreport, "message", lambda _f: "")
    monkeypatch.setattr(cleanup.flatpakreport, "message", lambda _f: "")
    config = _Config({"nte": {}})
    monkeypatch.setattr(
        storage,
        "mark_removed_here",
        lambda *_a: None if config.held else config.unlocked.append("mark"),
    )
    window = SimpleNamespace(
        config=config,
        _notice=SimpleNamespace(id="n1"),
        notice_banner=_hidden(),
        update_banner=_hidden(),
        _update_version="9",
        _start=lambda *_a, **_k: None,
    )
    found = [SimpleNamespace(key="k")]
    {
        "notice": lambda: banners.BannersMixin._dismiss_notice(window),
        "update": lambda: selfupdate.SelfUpdateMixin._dismiss_update(window),
        "broad": lambda: cleanup.CleanupMixin._show_sandbox_broad(window, found),
        "reach": lambda: cleanup.CleanupMixin._show_flatpak_reach(window, found),
        "removed": lambda: MainWindow._mark_removed_here(window, "nte", "/games/nte"),
    }[which]()
    assert config.saved == 1
    assert config.unlocked == []


# ---- a Sandbox start that fails early leaves nothing running ----------------------------------


class _Backend(SandboxMixin):
    def __init__(self, tmp_path):
        self.ctx = SimpleNamespace(profile={}, emit=lambda event: None)
        self.tmp_path = tmp_path

    def secure_mode_enabled(self):
        return True

    def _sandbox_check(self, subject):
        return gamesandbox.Located(binary="/usr/bin/bwrap")

    def _runtime_before_sandbox(self, argv, env):
        pass

    def _sandbox_prefix(self):
        return self.tmp_path

    def _sandbox_game_dir(self):
        return None

    def info(self, *args, **kwargs):
        pass


@pytest.mark.parametrize("flatpak", [True, False])
def test_an_early_failure_stops_the_link_relay(tmp_path, monkeypatch, flatpak):
    stopped = []
    monkeypatch.setattr(linkrelay.LinkRelay, "start", lambda self: tmp_path / "pipe")
    monkeypatch.setattr(linkrelay.LinkRelay, "stop", lambda self: stopped.append(self))
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: flatpak)
    monkeypatch.setattr(gamesandbox, "_flatpak_spawn", lambda: "/usr/bin/flatpak-spawn")

    def fail(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(gamesandbox.SandboxScratch, "create", fail)
    monkeypatch.setattr(_Backend, "_steam_runtime_tree", fail)
    backend = _Backend(tmp_path)
    with pytest.raises(OSError, match="disk full"):
        backend._secure_wrap(["wine"], {})
    assert backend._link_relay is None
    assert len(stopped) == 1


# ---- commands and values ----------------------------------------------------------------------


def test_a_folder_with_a_space_gives_a_command_that_works(monkeypatch):
    item = SimpleNamespace(title="G", label="game folder", path="/srv/My Games/$x", key="k")
    line = next(
        row for row in flatpakreport.message([item]).splitlines() if row.startswith("flatpak ")
    )
    assert shlex.split(line)[3] == "--filesystem=/srv/My Games/$x"


@pytest.fixture
def make_page(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(DiskSpacePanel, "refresh", lambda self: None)
    monkeypatch.setattr(SettingsPage, "_refresh_prefix_lock", lambda self, *a, **k: None)

    def make(**data):
        config = Config.load(tmp_path / "config.json")
        config.add_profile("sample", backend="wine")
        config.data.update(data)
        page = SettingsPage()
        qtbot.addWidget(page)
        page.load(config, "sample")
        return page

    return make


@pytest.mark.parametrize("value", ["fast", [1], float("nan"), -3])
def test_a_damaged_speed_limit_does_not_stop_settings(make_page, value):
    assert make_page(download_speed_limit=value).download_speed_limit.value() == 0


def test_an_old_backup_is_deleted_off_the_gui_thread(make_page, qtbot, monkeypatch):
    page = make_page()
    target = Path("/games/sample.broken-1")
    left = [target]
    threads = []

    def delete(_config, _name, path):
        threads.append(QThread.currentThread() is QCoreApplication.instance().thread())
        left.clear()
        return path

    monkeypatch.setattr(page, "_first_deletable_backup", lambda _n: left[0] if left else None)
    monkeypatch.setattr(prefixmove, "delete_backup", delete)
    monkeypatch.setattr(
        prefix_tools.QMessageBox,
        "question",
        lambda *_a, **_k: prefix_tools.QMessageBox.StandardButton.Yes,
    )
    page._delete_old_backup()
    assert page._backup_button is None or not page._backup_button.isEnabled()
    qtbot.waitUntil(lambda: "Deleted old prefix backup" in page.note.text(), timeout=5000)
    assert threads == [False]
    assert page._backup_button is None or page._backup_button.isEnabled()


def test_a_backup_that_cannot_be_deleted_is_reported(make_page, qtbot, monkeypatch):
    page = make_page()
    shown = []

    def delete(*_a):
        raise prefixmove.PrefixMoveError("only partly deleted")

    monkeypatch.setattr(page, "_first_deletable_backup", lambda _n: Path("/games/x.broken-1"))
    monkeypatch.setattr(prefixmove, "delete_backup", delete)
    box = prefix_tools.QMessageBox
    monkeypatch.setattr(box, "question", lambda *_a, **_k: box.StandardButton.Yes)
    monkeypatch.setattr(box, "warning", lambda _p, _t, text, *_a: shown.append(text))
    page._delete_old_backup()
    qtbot.waitUntil(lambda: bool(shown), timeout=5000)
    assert shown == ["only partly deleted"]


# ---- a worker's slot ---------------------------------------------------------------------------


class _Worker:
    def __init__(self, operation, *, finished=False):
        self.operation = operation
        self.finished = finished
        self.cancelled = False

    def isRunning(self):
        return not self.finished

    def isFinished(self):
        return self.finished

    def cancel(self):
        self.cancelled = True

    def setParent(self, _parent):
        pass


@pytest.fixture
def controller(qtbot, tmp_path):
    config = Config.load(tmp_path / "config.json")
    config.add_profile("a", backend="wine")
    ctl = workers.BackendController(config)
    ctl.spawned = []
    ctl._spawn = lambda profile, operation, payload=None: ctl.spawned.append(operation)
    yield ctl
    ctl._workers.clear()


def test_a_running_check_of_a_removed_game_is_still_waited_for_at_exit(controller):
    worker = _Worker("status")
    controller._workers["a"] = worker
    try:
        controller.forget("a")
        assert "a" not in controller._workers and worker.cancelled
        assert worker in workers._detached
    finally:
        workers._detached.discard(worker)


def test_an_operation_waits_for_the_result_of_the_one_that_just_ended(controller):
    worker = _Worker("install", finished=True)
    controller._workers["a"] = worker
    assert controller.start("a", "launch") is True
    assert controller._workers["a"] is worker and controller.spawned == []
    controller._finish("a", "install", worker)
    controller._on_worker_finished("a", worker)
    assert controller.spawned == ["launch"]


# ---- files -------------------------------------------------------------------------------------


def test_a_link_to_a_missing_folder_is_not_writable(tmp_path):
    link = tmp_path / "games"
    link.symlink_to(tmp_path / "gone")
    assert "link" in (fstype.write_problem(link / "nte") or "")
    assert fstype.write_problem(tmp_path / "new" / "nte") is None


def test_clearing_an_unknown_marker_does_nothing(tmp_path):
    folderproof.clear(tmp_path, "no-such-role")


@pytest.mark.parametrize("broken", [True, False])
def test_the_old_patch_stays_when_the_new_patcher_cannot_be_fetched(
    tmp_path, monkeypatch, broken
):
    order = []
    tool = externalpatch.CPDD_EN

    def get(*_a, **_k):
        order.append("fetch")
        if broken:
            raise externalpatch.ExternalToolError("offline")
        return "v1", tmp_path / "x.exe", False

    monkeypatch.setattr(externalops, "_get_exe", get)
    monkeypatch.setattr(externalops.externalpatch, "write_launcher_config", lambda *_a: None)
    monkeypatch.setattr(externalops, "_link_into_prefix", lambda *_a: order.append("link"))
    monkeypatch.setattr(externalops, "_remove_overlays", lambda *_a: order.append("overlays"))
    monkeypatch.setattr(externalops, "_run_windowed_once", lambda *_a: order.append("run"))
    backend = SimpleNamespace(info=lambda _t: None, ctx=None)

    def run():
        externalops._run_windowed(
            backend, tool, tmp_path, None, None, prepare=lambda: order.append("clear")
        )

    if broken:
        with pytest.raises(externalops.BackendError, match="offline"):
            run()
        assert order == ["fetch"]
    else:
        run()
        assert order == ["fetch", "clear", "link", "overlays", "run"]


def test_art_on_disk_is_used_when_the_time_ran_out(tmp_path, monkeypatch):
    monkeypatch.setattr(news, "NEWS_DEADLINE", -1)
    monkeypatch.setattr(workers, "supports_media", lambda _k: False)
    monkeypatch.setattr(artwork, "cache_dir", lambda: tmp_path)
    profile = {"backend": "wine", "title": "Sample"}
    cached = tmp_path / f"{artwork.slug(profile, 'Sample')}-cover-wide.webp"
    cached.write_bytes(b"x")
    config = Config.load(tmp_path / "config.json")
    config.add_profile("a", **profile)
    worker = workers.BackendWorker(config, "a", "media")
    found = worker._load_media(SimpleNamespace(ctx=SimpleNamespace(profile=profile), kind="wine"))
    assert found["hero"] == str(cached)


def test_a_record_behind_a_link_or_a_pipe_is_not_read(tmp_path):
    real = tmp_path / "real.done"
    real.write_text('{"sequence": 3}')
    assert directdl._read_done(real) == {"sequence": 3}
    link = tmp_path / "link.done"
    link.symlink_to(real)
    assert directdl._read_done(link) is None
    pipe = tmp_path / "pipe.done"
    os.mkfifo(pipe)
    # On its own thread: the old code waits for a writer that never comes.
    found = []
    thread = threading.Thread(target=lambda: found.append(directdl._read_done(pipe)), daemon=True)
    thread.start()
    thread.join(5)
    if thread.is_alive():
        os.close(os.open(pipe, os.O_RDWR))
    assert found == [None]


def test_a_predownload_does_not_write_through_a_linked_cache_folder(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "files").symlink_to(outside)
    remote = directdl.RemoteFile("a.bin", "https://example.invalid/a.bin", size=1, md5="0" * 32)
    plan = directdl.Plan(game_tag="G", version="1", files=(remote,))
    with pytest.raises(directdl.DirectError, match="symlink"):
        directdl.predownload(plan, tmp_path / "game", cache, files=[remote])
    assert list(outside.iterdir()) == []


def test_checking_a_big_installed_file_can_be_cancelled(tmp_path):
    big = tmp_path / "big.pak"
    big.write_bytes(b"x" * 10)
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        directdl._7z_entry_current(big, SimpleNamespace(size=10, crc=1), cancel)


# ---- the keyring answer --------------------------------------------------------------------------


def test_the_remember_notice_does_not_wait_for_the_keyring(qtbot, tmp_path, monkeypatch):
    from nadare.gui.main_window_parts import accounts

    config = Config.load(tmp_path / "config.json")
    config.add_profile("a", backend="wine", remember_me=True)
    release = threading.Event()
    shown, threads = [], []

    def store(**_k):
        threads.append(threading.current_thread())
        release.wait(5)
        return SimpleNamespace(secure=False)

    monkeypatch.setattr(accounts.secrets, "SecretStore", store)
    monkeypatch.setattr(accounts.QMessageBox, "information", lambda *a: shown.append(a[2]))

    class Window(QWidget, accounts.AccountsMixin):
        pass

    window = Window()
    qtbot.addWidget(window)
    window.config = config
    window._closing = False
    window._current_profile = ""
    window._remember_watching = set()
    window._remember_notice = {"a": "No keyring."}
    # The answer is still pending here; the old code only came back after it.
    threading.Timer(0.3, release.set).start()
    window._show_remember_notice("a")
    assert shown == []
    qtbot.waitUntil(lambda: bool(shown), timeout=5000)
    assert threads[0] is not threading.main_thread()
    assert "turned off" in shown[0] and config.profile("a")["remember_me"] is False


# ---- a changed Wine prefix in Settings -----------------------------------------------------------


@pytest.mark.parametrize("extra", [False, True])
def test_settings_refuses_a_prefix_folder_that_holds_other_files(tmp_path, extra):
    from nadare.gui.settings_parts.options import OptionsMixin
    from nadare.gui.settings_parts.persistence import PersistenceMixin

    folder = tmp_path / "photos"
    folder.mkdir()
    (folder / "cat.jpg").write_bytes(b"x")
    page = SimpleNamespace(
        _config=None,
        _profile="mine",
        _option_widgets={"prefix": SimpleNamespace(text=lambda: str(folder))},
        _option_value=OptionsMixin._option_value,
    )
    if extra:  # already this game's prefix, kept under the older mapping: not a new choice
        saved = {"extra": {"prefix": str(folder)}}
        assert PersistenceMixin._unsafe_folder_message(page, saved) == ""
    else:
        assert "holds other files" in PersistenceMixin._unsafe_folder_message(page, {})


@pytest.mark.parametrize("keep", [5, True, {"a": 1}])
def test_a_damaged_rebuild_record_does_not_stop_the_recovery(tmp_path, keep):
    config = Config.load(tmp_path / "config.json")
    prefix, backup = tmp_path / "prefix", tmp_path / "prefix.old"
    prefix.mkdir()
    record = {"prefix": str(prefix), "backup": str(backup), "keep": keep}
    proof = folderproof.stamp(prefix, "rebuild")
    record |= proof.record()
    config.add_profile("a", backend="wine", prefix=str(prefix), **{prefixmove.REBUILD_KEY: record})
    prefix.rename(backup)
    notes = prefixmove.finish_interrupted_rebuilds(config)
    assert "put back" in notes[0] and prefix.is_dir()


def test_looking_for_copies_does_not_hold_up_the_window(make_page, monkeypatch):
    from nadare.core import gamefinder

    page = make_page()
    release, threads, asked = threading.Event(), [], []

    def find(*_a):
        threads.append(threading.current_thread())
        release.wait(5)
        return []

    monkeypatch.setattr(gamefinder, "find_copies", find)
    monkeypatch.setattr(page, "_in_folder_model", lambda: True)
    monkeypatch.setattr(page, "_change_location_with", lambda *a: asked.append(a[1:]))
    monkeypatch.setattr(page, "_choose_library", lambda *_a: asked.append("too early"))
    threading.Timer(0.3, release.set).start()
    page._change_location()
    assert asked == [] and not page.change_location_button.isEnabled()
    settle()
    assert threads[0] is not threading.main_thread()
    assert asked == [(page._profile, [])] and page.change_location_button.isEnabled()

    page._change_location()
    page._profile = "another"  # its page was opened before the answer came
    settle()
    assert len(asked) == 1
