# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic game updates in the background, step 1 (#2375).

A per-game "Update automatically" switch (off by default) on the games Nadare downloads itself.
When a status shows an update, Nadare starts it on its own: never while a game is running,
never when it would have to ask something first, and paused when a game starts, resumed when
the last game ends.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nadare.backends.direct import DirectBackend
from nadare.core import autoupdate
from nadare.core import backends as core_backends
from nadare.core.backends import Status
from nadare.core.directkinds import DIRECT_KINDS
from nadare.gui.main_window_parts.autoupdate import AutoUpdateMixin


# ---- the setting ---------------------------------------------------------------------------
def test_the_switch_is_off_by_default():
    assert autoupdate.OPTION.key == "auto_update"
    assert autoupdate.OPTION.kind == "bool"
    assert autoupdate.OPTION.default is False
    assert "update" in autoupdate.OPTION.label.lower()


def test_every_game_nadare_downloads_itself_has_the_switch():
    missing = []
    for kind in sorted(DIRECT_KINDS):
        cls = core_backends.get(kind)
        if not issubclass(cls, DirectBackend):
            continue
        if not any(option.key == "auto_update" for option in cls.options):
            missing.append(kind)
    assert not missing


def test_games_with_their_own_launcher_have_no_switch():
    cls = core_backends.get("launcher-nikke")
    assert not any(option.key == "auto_update" for option in cls.options)


@pytest.mark.parametrize(
    ("data", "on"),
    [
        ({}, False),
        ({"auto_update": True}, True),
        ({"auto_update": False}, False),
        ({"extra": {"auto_update": True}}, True),
        ({"auto_update": "yes"}, False),
    ],
)
def test_enabled_reads_the_profile(data, on):
    assert autoupdate.enabled(data) is on


# ---- when it may start ---------------------------------------------------------------------
GO = dict(
    state="update_available",
    enabled=True,
    check_updates=True,
    busy=False,
    predownloading=False,
    playing=False,
    needs_confirmation=False,
)


def test_it_starts_when_nothing_holds_it():
    assert autoupdate.hold_reason(**GO) is None


@pytest.mark.parametrize(
    ("change", "word"),
    [
        ({"enabled": False}, "off"),
        ({"check_updates": False}, "off"),
        ({"state": "installed"}, "no update"),
        ({"state": "error"}, "no update"),
        ({"busy": True}, "busy"),
        ({"predownloading": True}, "busy"),
        ({"playing": True}, "playing"),
        ({"needs_confirmation": True}, "question"),
    ],
)
def test_what_holds_it(change, word):
    reason = autoupdate.hold_reason(**{**GO, **change})
    assert reason is not None and word in reason


# ---- the window side -----------------------------------------------------------------------
class FakeController:
    def __init__(self):
        self.started: list[tuple[str, str]] = []
        self.paused: list[str] = []
        self.resumed: list[str] = []
        self.launching: list[str] = []
        self.busy: set[str] = set()

    def launching_profiles(self):
        return list(self.launching)

    def is_busy(self, profile):
        return profile in self.busy

    def pause(self, profile):
        self.paused.append(profile)
        return True

    def resume(self, profile):
        self.resumed.append(profile)
        return True

    def paused_operation(self, profile):
        return ""


class FakeWindow(AutoUpdateMixin):
    def __init__(self, profiles, status="update_available"):
        self.config = SimpleNamespace(profiles=profiles, data={"check_updates": True})
        self.controller = FakeController()
        self.predownloads = SimpleNamespace(
            is_busy=lambda profile: False, is_paused=lambda profile: False
        )
        self._snapshots = {
            name: {"status": Status(state=status, version="1.0")} for name in profiles
        }
        self.side: list[str] = []
        self.notice_needed = False

    def _snapshot(self, profile):
        return self._snapshots.setdefault(profile, {})

    def _start(self, profile, operation, payload=None, *, silent=False):
        self.controller.started.append((profile, operation))
        self.controller.busy.add(profile)
        return True

    def _game_title(self, profile):
        return profile.title()

    def _set_side_status(self, text):
        self.side.append(text)

    def _needs_notice(self, profile):
        return self.notice_needed

    def _unofficial_accepted(self):
        return True


def _window(**profile):
    return FakeWindow({"wuwa": {"backend": "direct-wuwa", **profile}})


def test_an_update_found_starts_on_its_own_when_switched_on():
    win = _window(auto_update=True)
    assert win._maybe_auto_update("wuwa") is True
    assert win.controller.started == [("wuwa", "update")]
    assert "wuwa" in win._auto_updating()
    assert any("automatically" in line for line in win.side)


def test_nothing_starts_with_the_switch_off():
    win = _window()
    assert win._maybe_auto_update("wuwa") is False
    assert win.controller.started == []


def test_nothing_starts_while_a_game_runs():
    win = _window(auto_update=True)
    win.controller.launching = ["other"]
    assert win._maybe_auto_update("wuwa") is False
    assert win.controller.started == []


def test_nothing_starts_when_it_would_have_to_ask_first():
    win = _window(auto_update=True)
    win.notice_needed = True
    assert win._maybe_auto_update("wuwa") is False


def test_nothing_starts_for_a_game_without_the_switch():
    win = FakeWindow({"nikke": {"backend": "launcher-nikke", "auto_update": True}})
    assert win._maybe_auto_update("nikke") is False


def test_a_game_starting_pauses_the_automatic_updates_and_its_end_resumes_them():
    win = _window(auto_update=True)
    win._maybe_auto_update("wuwa")
    win._auto_update_pause_for_play("other")
    assert win.controller.paused == ["wuwa"]

    win.controller.launching = ["other"]
    win._auto_update_resume_after_play()
    assert win.controller.resumed == []  # still playing

    win.controller.launching = []
    win._auto_update_resume_after_play()
    assert win.controller.resumed == ["wuwa"]
    assert "wuwa" in win._auto_updating()  # paused again if another game starts


def test_an_update_the_player_started_is_not_paused():
    win = _window(auto_update=True)
    win._auto_update_pause_for_play("other")
    assert win.controller.paused == []


def test_the_end_of_an_automatic_update_is_reported_once():
    win = _window(auto_update=True)
    win._maybe_auto_update("wuwa")
    assert win._auto_update_ended("wuwa") is True
    assert win._auto_update_ended("wuwa") is False


# ---- wired into the real window ------------------------------------------------------------
@pytest.fixture
def window(tmp_path, qapp):
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    config = Config.load(tmp_path / "config.json")
    config.add_profile("wuwa", backend="direct-wuwa")
    config.profiles["wuwa"]["auto_update"] = True
    config.add_profile("other", backend="direct-wuwa")
    win = MainWindow(config)
    win._current_profile = "other"
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


def test_a_status_with_an_update_starts_it_in_the_window(window, monkeypatch):
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    monkeypatch.setattr(window, "_needs_notice", lambda profile: False)
    monkeypatch.setattr(window.controller, "is_busy", lambda profile: False)  # startup probes
    monkeypatch.setattr(
        window, "_start", lambda p, op, payload=None, silent=False: seen.append((p, op)) or True
    )
    window._snapshot("wuwa")["status"] = Status(state="update_available", version="1.0")
    window._after_status("wuwa")
    assert ("wuwa", "update") in seen


def test_starting_a_game_pauses_the_automatic_updates(window, monkeypatch):
    paused: list[str] = []
    monkeypatch.setattr(window.controller, "start", lambda *a, **k: True)
    monkeypatch.setattr(window.controller, "pause", lambda p: paused.append(p) or True)
    monkeypatch.setattr(window, "_show_launch_sheet", lambda profile: None)
    window._auto_updating().add("wuwa")
    assert window._start("other", "launch")
    assert paused == ["wuwa"]


def test_the_last_game_ending_resumes_them(window, monkeypatch):
    resumed: list[str] = []
    monkeypatch.setattr(window.controller, "resume", lambda p: resumed.append(p) or True)
    window._auto_updating().add("wuwa")
    window._auto_paused().add("wuwa")
    window._on_cancelled("other", "launch")
    assert resumed == ["wuwa"]


def test_a_failed_automatic_update_asks_nothing(window, monkeypatch):
    from nadare.gui.main_window_parts import operations

    boxes: list[str] = []
    monkeypatch.setattr(
        operations.QMessageBox, "exec", lambda box: boxes.append(box.windowTitle()) or 0
    )
    window._auto_updating().add("wuwa")
    window._on_failed("wuwa", "update", "Not enough free space")
    assert boxes == []
    assert "wuwa" not in window._auto_updating()

    window._on_failed("wuwa", "update", "Not enough free space")  # one the player started
    assert len(boxes) == 1


def test_a_failed_or_stopped_automatic_update_waits_before_trying_again(monkeypatch):
    from nadare.gui.main_window_parts import autoupdate as part

    clock = [1000.0]
    monkeypatch.setattr(part.time, "monotonic", lambda: clock[0])
    win = _window(auto_update=True)
    win._maybe_auto_update("wuwa")
    win.controller.busy.clear()
    win._auto_update_ended("wuwa", ok=False)
    assert win._maybe_auto_update("wuwa") is False  # the next status must not start it again
    clock[0] += autoupdate.RETRY_AFTER + 1
    assert win._maybe_auto_update("wuwa") is True


def test_an_update_the_player_paused_is_left_paused():
    win = _window(auto_update=True)
    win.controller.paused_operation = lambda profile: "update"
    assert win._maybe_auto_update("wuwa") is False


# ---- Background downloads and the tray (#2375) ------------------------------------------
@pytest.mark.parametrize("flag", ["_closing", "_quit_after_games", "_tray_quitting",
                                  "_close_requested_by_signal", "_confirming_close",
                                  "_launch_sheet"])
def test_no_start_or_resume_during_exit_or_launch(flag):
    win = _window(auto_update=True)
    setattr(win, flag, True)
    win._auto_paused().add("other")
    assert not win._maybe_auto_update("wuwa")
    win._auto_update_resume_after_play()
    assert not win.controller.resumed


def test_reentrant_status_cannot_start_twice(monkeypatch):
    win = _window(auto_update=True)
    calls = []

    def start(profile, operation, payload=None, **kwargs):
        calls.append(payload)
        if len(calls) == 1:
            win._maybe_auto_update(profile)
        return True

    monkeypatch.setattr(win, "_start", start)
    assert win._maybe_auto_update("wuwa")
    assert calls == ["automatic"]


def test_external_game_pauses_until_last_game_exits(window, monkeypatch):
    pauses, resumes = [], []
    monkeypatch.setattr(window.controller, "pause", lambda p: pauses.append(p) or True)
    monkeypatch.setattr(window.controller, "resume", lambda p: resumes.append(p) or True)
    window._auto_updating().add("wuwa")
    window._on_result("other", "status", Status(state="running", running=True))
    assert pauses == ["wuwa"]
    window._auto_update_resume_after_play()
    assert not resumes
    window._on_result("other", "status", Status(state="installed"))
    assert resumes == ["wuwa"]


def test_late_pause_is_retried_and_stop_clears_ownership(monkeypatch):
    win = _window(auto_update=True)
    win._auto_updating().add("wuwa")
    win._auto_paused().add("wuwa")
    monkeypatch.setattr(win.controller, "resume", lambda p: False)
    win._auto_update_resume_after_play()
    assert "wuwa" in win._auto_paused()
    assert win._auto_update_ended("wuwa", ok=False)
    assert not win._auto_paused() and not win._auto_updating()
    assert not win._maybe_auto_update("wuwa")


def test_tray_polls_for_external_games_and_new_versions(window, monkeypatch):
    seen = []
    monkeypatch.setattr(window, "_start", lambda p, op, **kw: seen.append((p, op)) or True)
    monkeypatch.setattr(window, "_has_direct_manifest", lambda p: True)
    monkeypatch.setattr(window.controller, "is_busy", lambda p: False)
    window._probe_active.clear()
    window._probe_queue.clear()
    monkeypatch.setattr(window, "_maybe_start_check_update", window._real_maybe_start_check_update)
    window._update_checked.clear()
    window._snapshot("wuwa")["status"] = Status("installed")
    window._auto_updating().add("wuwa")
    window._refresh_tray_tooltip()
    assert ("other", "status") in seen
    window._auto_updating().clear()
    window._refresh_tray_tooltip()
    assert ("wuwa", "check_update") in seen
    window._tray_quitting = True
    seen.clear()
    window._refresh_tray_tooltip()
    assert not seen


def test_automatic_predownload_uses_own_controller_and_hold(window, monkeypatch):
    seen = []
    monkeypatch.setattr(window, "_needs_notice", lambda p: False)
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    monkeypatch.setattr(window.controller, "is_busy", lambda p: False)
    monkeypatch.setattr(window.predownloads, "start", lambda *args: seen.append(args) or True)
    monkeypatch.setattr(window, "_show_predownload_error", lambda *a: pytest.fail("dialog"))
    status = Status(state="installed", data={"predownload_version": "2"})
    window._snapshot("wuwa")["status"] = status
    window._after_status("wuwa")
    assert seen == [("wuwa", "predownload", "automatic")]
    window._on_predownload_failed("wuwa", "predownload", "Too little space.")
    window._after_status("wuwa")
    assert len(seen) == 1
    window._auto_update_held_until().clear()
    status.data["predownload_ready"] = True
    window._after_status("wuwa")
    assert len(seen) == 1


def test_background_failure_keeps_update_available(window, monkeypatch):
    window._current_profile = "wuwa"
    window._auto_updating().add("wuwa")
    status = Status(state="update_available")
    window._snapshot("wuwa")["status"] = status
    monkeypatch.setattr(window.game, "fail", lambda *a, **k: pytest.fail("retry dialog"))
    window._on_failed("wuwa", "update", "The space needed is unknown.")
    assert window._snapshot("wuwa")["status"] is status
    assert "wuwa" in window._auto_update_held_until()


@pytest.fixture
def space():
    from nadare.core import background_space

    return background_space


def test_reserve_sizes(space):
    from nadare.backends.direct_silverpalace import GAME_PACK_BYTES
    from nadare.backends.launcher import NIKKE_GAME_RESOURCES_BYTES

    assert space.reserve_bytes("silverpalace", 0) == GAME_PACK_BYTES
    assert space.reserve_bytes("nikke", 0) == NIKKE_GAME_RESOURCES_BYTES
    assert space.reserve_bytes("aethergazer", 0) >= 8 * 2**30
    assert space.reserve_bytes("other", 100 * 2**30) == 18 * 2**30


def test_live_volume_and_progress_stop(space, tmp_path, monkeypatch):
    from nadare.core import diskspace
    from nadare.core.backends import BackendContext, BackendError
    from nadare.core.events import Cancelled, Event

    reserve = space.reserve_bytes("test", 0)
    free = [reserve + 100]
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: free[0])
    ctx = BackendContext("one", {}, None)
    with space.Guard(ctx, tmp_path, "test", 0) as guard:
        guard.require(100)
        ctx.emit(Event("progress", "Downloading"))
        assert not ctx.cancel.cancelled
        free[0] -= 1
    with pytest.raises(BackendError, match="space"):
        with space.Guard(ctx, tmp_path, "test", 0) as guard:
            guard.require(100)
    with pytest.raises(BackendError, match="space"):
        with space.Guard(ctx, tmp_path, "test", 0) as guard:
            guard.require(99)
            free[0] = reserve - 1
            ctx.emit(Event("progress", "Downloading"))
            with pytest.raises(Cancelled):
                ctx.cancel.raise_if_cancelled()
    assert ctx.cancel.cancelled


def test_loose_peak_and_predownload(space, tmp_path, monkeypatch):
    from nadare.core import directdl
    from nadare.core.events import Cancel

    monkeypatch.setattr(directdl.download_module, "join_room", lambda url, size: 3)
    (tmp_path / "old").write_bytes(b"abc")
    files = tuple(directdl.RemoteFile(name, "https://example.invalid", size)
                  for name, size in (("old", 10), ("new", 20)))
    plan = directdl.Plan("silverpalace", "2", files=files)
    assert space.update_peak(plan, tmp_path, Cancel(), workers=2) == 7 + 10 + 20 + 6
    assert space.predownload_peak(plan, tmp_path, tmp_path / "cache", Cancel(), files) == 36


def test_unknown_sizes_and_archive_floors_are_not_peaks(space, tmp_path):
    from nadare.core import directdl
    from nadare.core.events import Cancel

    file = directdl.RemoteFile("game", "https://example.invalid")
    archive = directdl.Archive("pack", directdl.RemoteFile("pack", file.url, 123))
    for plan in (directdl.Plan("test", "2", files=(file,)),
                 directdl.Plan("test", "2", archives=(archive,))):
        assert space.update_peak(plan, tmp_path, Cancel(), workers=1) is None


def test_patch_staging_and_whole_file_fallback(space, tmp_path):
    from nadare.core import directdl, kuropatch
    from nadare.core.events import Cancel

    file = directdl.RemoteFile("game", "https://example.invalid", 30)
    group = kuropatch.Group(file, (), (kuropatch.FileRef("game", "", 100),))
    patches = kuropatch.PatchPlan(groups=(group,), publisher_disk_bytes=99)
    plan = directdl.Plan("wuwa", "2", files=(file,))
    assert space.update_peak(plan, tmp_path, Cancel(), workers=1, patches=patches) >= (
        130 + kuropatch.SPARE_BYTES
    )
    larger = kuropatch.PatchPlan(publisher_disk_bytes=200)
    assert space.update_peak(plan, tmp_path, Cancel(), workers=1, patches=larger) >= 200


def test_endfield_counts_writes_and_held_parts(space, tmp_path):
    from nadare.core import directdl, endfieldpatch

    part = directdl.RemoteFile("part", "https://example.invalid", 30)
    info = endfieldpatch.PatchInfo("1", "2", (part,), 30, 60, part, "")
    (tmp_path / "part.part").write_bytes(bytes(10))
    assert endfieldpatch.peak_bytes(info, tmp_path, 80) == 100 + endfieldpatch.SPARE_BYTES
    assert endfieldpatch.peak_bytes(info, tmp_path, 10) == 50 + endfieldpatch.SPARE_BYTES


def test_sophon_chunks_and_diffs(space, tmp_path, monkeypatch):
    from nadare.core import directdl, sophon, sophon_ldiff
    from nadare.core.events import Cancel

    chunk = sophon.ChunkEntry("abc", "", 0, 12, 5, "")
    files = [sophon.FileEntry("old", 12, "", (chunk,)), sophon.FileEntry("new", 20, "", ())]
    (tmp_path / "old").write_bytes(bytes(10))
    pkg = sophon.SophonPackage("game", "", "", "", 32)
    plan = directdl.Plan("g", "2", sophon=(pkg,))
    monkeypatch.setattr(sophon, "_load_manifest", lambda *a: files)
    monkeypatch.setattr(sophon, "_needed_chunks", lambda *a: {"abc": chunk})
    assert space.predownload_peak(plan, tmp_path, tmp_path / "cache", Cancel(), None) == 5
    assert space.update_peak(plan, tmp_path, Cancel(), workers=1) >= 32
    diff = SimpleNamespace(blob="one", blob_size=50, blob_md5="", length=7)
    items = [SimpleNamespace(entry=e, diff=diff) for e in files]
    source = SimpleNamespace(diff_url="https://example.invalid/diff", diff_suffix="")
    monkeypatch.setattr(sophon_ldiff, "prepare", lambda *a: (source, items))
    monkeypatch.setattr(sophon_ldiff.download_module, "join_room", lambda url, size: 0)
    # The blob, then every staged output plus the largest slice (12 + 20 + 7), as apply_patches
    # checks.
    assert space.update_peak(plan, tmp_path, Cancel(), workers=1) >= 50 + 39 + 32


def test_ldiff_estimate_counts_the_range_join_when_it_is_larger(monkeypatch):
    # The estimate is apply_patches' own check with no blob kept yet (#2443): the blobs, then the
    # larger of the range join and the staged outputs.
    from nadare.core import sophon, sophon_ldiff

    source = SimpleNamespace(diff_url="https://example.invalid/diff", diff_suffix="")
    diff = SimpleNamespace(blob="one", blob_size=50, blob_md5="", length=7)
    items = [SimpleNamespace(entry=sophon.FileEntry("a", 12, "", ()), diff=diff)]
    monkeypatch.setattr(sophon_ldiff.download_module, "join_room", lambda url, size: 0)
    assert sophon_ldiff.peak_bytes(source, items) == 50 + 12 + 7
    monkeypatch.setattr(sophon_ldiff.download_module, "join_room", lambda url, size: 400)
    assert sophon_ldiff.peak_bytes(source, items) == 50 + 400
    assert sophon_ldiff.peak_bytes(None, items) == 0


def test_real_direct_status_and_running_shortcut():
    win = _window(auto_update=True)
    win.config.profiles["other"] = {}
    win._snapshot("wuwa")["status"] = Status(state="installed", data={"update_available": True})
    win._snapshot("other")["status"] = Status(state="running", running=True)
    assert not win._maybe_auto_update("wuwa")
    win._snapshot("other")["status"] = Status(state="installed")
    assert win._maybe_auto_update("wuwa")


@pytest.mark.parametrize("operation", ["update", "predownload"])
def test_worker_checks_before_writing_only_for_automatic_downloads(
    tmp_path, monkeypatch, operation
):
    from nadare.core import directdl
    from nadare.core.backends import BackendContext, BackendError
    from nadare.gui.workers import BackendWorker

    target = tmp_path / "game"
    target.touch()
    plan = directdl.Plan("test", "2", files=(directdl.RemoteFile("x", "https://example.invalid"),))
    ctx = BackendContext("one", {"auto_update": True}, SimpleNamespace(data={}))
    backend = DirectBackend(ctx)
    for name, value in {
        "install_dir": tmp_path, "direct_target": target, "_read_version_file": {"version": "1"},
        "_load_manifest": plan, "_trusted_installed_files": None, "_plan_not_newer": False,
        "_require_storage": None, "_refuse_if_running": None, "_refuse_if_steam_managed": None,
        "_refuse_if_no_space": None, "_refuse_downgrade": None, "_predownload_cache_for": None,
        "plan_kwargs": {},
    }.items():
        monkeypatch.setattr(backend, name, lambda *a, result=value: result)
    monkeypatch.setattr(DirectBackend, "predownload_factory", staticmethod(lambda *a: plan))
    monkeypatch.setattr(DirectBackend, "supports_predownload", True)
    monkeypatch.setattr(backend, "_install_marker_path", lambda: tmp_path / "marker")

    class Writing(Exception):
        pass

    def writing(*args, **kwargs):
        raise Writing

    monkeypatch.setattr(backend, "_write_install_marker", writing)
    monkeypatch.setattr(directdl, "predownload", writing)
    with pytest.raises(BackendError, match="space"):
        BackendWorker(ctx.config, "one", operation, payload="automatic")._dispatch(backend)
    with pytest.raises(Writing):
        BackendWorker(ctx.config, "one", operation)._dispatch(backend)


def test_streamed_zip_counts_unpack_and_fallback(space, tmp_path, monkeypatch):
    import io
    import zipfile

    from nadare.core import directdl
    from nadare.core.events import Cancel

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("game", bytes(2000))
    length = len(buf.getvalue())
    monkeypatch.setattr(directdl, "_stream_reader", lambda *a, **k: buf)
    part = directdl.RemoteFile("pack", "https://example.invalid", length)
    archive = directdl.Archive("pack", part, stream=True)
    plan = directdl.Plan("test", "2", archives=(archive,))
    assert space.update_peak(plan, tmp_path, Cancel(), workers=1) >= 2000 + length


def test_tray_does_no_extra_work_when_disabled(window, monkeypatch):
    window.config.data["check_updates"] = False
    window.config.profiles["wuwa"]["auto_update"] = False
    window._snapshot("other")["status"] = Status(state="running", running=True)
    seen = []
    monkeypatch.setattr(window, "_pump_probes", lambda: seen.append(True))
    window._refresh_tray_tooltip()
    assert not seen


def test_launch_queued_behind_status_blocks_background_start():
    win = _window(auto_update=True)
    win._busy = {"other": "launch"}
    assert not win._maybe_auto_update("wuwa")


def test_play_interrupted_predownload_restarts_without_failure_hold(window, monkeypatch):
    monkeypatch.setattr(window, "_needs_notice", lambda p: False)
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    monkeypatch.setattr(window.controller, "is_busy", lambda p: False)
    seen = []
    monkeypatch.setattr(window.predownloads, "start", lambda *args: seen.append(args) or True)
    monkeypatch.setattr(window.predownloads, "cancel", lambda p: seen.append(p))
    status = Status(state="installed", data={"predownload_version": "2"})
    window._snapshot("wuwa")["status"] = status
    window._after_status("wuwa")
    window._auto_update_pause_for_play("other")
    window._on_predownload_cancelled("wuwa", "predownload")
    window._auto_update_resume_after_play()
    assert seen == [("wuwa", "predownload", "automatic"), "wuwa",
                    ("wuwa", "predownload", "automatic")]


def test_space_guard_checks_both_endfield_phases(space, tmp_path, monkeypatch):
    from nadare.core import directdl, endfieldpatch
    from nadare.core.backends import BackendContext

    part = directdl.RemoteFile("part", "https://example.invalid", 30)
    info = endfieldpatch.PatchInfo("1", "2", (part,), 30, 60, part, "")
    plan = directdl.Plan("endfield", "2", extra={endfieldpatch.EXTRA_KEY: info})
    guard = space.Guard(BackendContext("g", {}, None), tmp_path, "endfield", 0)
    monkeypatch.setattr(space, "update_peak", lambda *a, **k: 200)
    monkeypatch.setattr(endfieldpatch, "_load_list", lambda *a: [])
    monkeypatch.setattr(endfieldpatch, "_write_bytes", lambda *a: 80)
    seen = []
    monkeypatch.setattr(guard, "require", seen.append)
    guard.check_update(plan, "1", None)
    guard.check_update(plan, "0", None)
    assert seen == [200 + 110 + endfieldpatch.SPARE_BYTES, 200]


def test_automatic_predownload_shortfall_stops_before_cache_write(tmp_path, monkeypatch):
    from nadare.core import directdl, diskspace
    from nadare.core.backends import BackendContext, BackendError
    from nadare.gui.workers import BackendWorker

    target = tmp_path / "game"
    target.touch()
    file = directdl.RemoteFile("x", "https://example.invalid", 10)
    plan = directdl.Plan("test", "2", files=(file,))
    ctx = BackendContext("one", {"auto_update": True}, SimpleNamespace(data={}))
    backend = DirectBackend(ctx)
    monkeypatch.setattr(backend, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(backend, "direct_target", lambda: target)
    monkeypatch.setattr(backend, "_read_version_file", lambda: {"version": "1"})
    monkeypatch.setattr(backend, "_plan_not_newer", lambda v: False)
    monkeypatch.setattr(backend, "_require_storage", lambda: None)
    monkeypatch.setattr(backend, "_refuse_if_steam_managed", lambda: None)
    monkeypatch.setattr(DirectBackend, "predownload_factory", staticmethod(lambda *a: plan))
    monkeypatch.setattr(DirectBackend, "supports_predownload", True)
    monkeypatch.setattr(diskspace, "free_bytes", lambda root: 8 * 2**30 + 9)
    monkeypatch.setattr(backend, "_remove_other_predownload_caches", lambda p: pytest.fail("write"))
    with pytest.raises(BackendError, match="space"):
        BackendWorker(ctx.config, "one", "predownload", payload="automatic")._dispatch(backend)


def test_status_refresh_keeps_space_reason_for_open_game(window, monkeypatch):
    window._current_profile = "wuwa"
    monkeypatch.setattr(window, "_start", lambda *a, **kw: True)
    window._auto_updating().add("wuwa")
    window._on_failed("wuwa", "update", "Not enough free space.")
    status = Status(state="installed", data={"update_available": True})
    window._on_result("wuwa", "status", status)
    assert "Not enough free space." in window.side_status.text()
    window._on_result("wuwa", "status", Status(state="installed"))
    assert "Not enough free space." not in window.side_status.text()


def test_predownload_needs_a_compressed_size(space, tmp_path, monkeypatch):
    from nadare.core import directdl, sophon
    from nadare.core.events import Cancel

    pkg = sophon.SophonPackage("game", "", "", "", 32)
    plan = directdl.Plan("g", "2", sophon=(pkg,))
    chunk = sophon.ChunkEntry("abc", "", 0, 12, 0, "")
    monkeypatch.setattr(sophon, "_load_manifest", lambda *a: [])
    monkeypatch.setattr(sophon, "_needed_chunks", lambda *a: {"abc": chunk})
    assert space.predownload_peak(plan, tmp_path, tmp_path / "cache", Cancel(), None) is None


def test_close_to_tray_keeps_download_and_quit_blocks_starts(window, monkeypatch):
    window.config.data["keep_in_tray"] = True
    monkeypatch.setattr(window, "_tray", SimpleNamespace(hide=lambda: None))
    monkeypatch.setattr(window, "_confirm_close", lambda: True)
    monkeypatch.setattr(window.controller, "start", lambda *a, **kw: True)
    window._auto_updating().add("wuwa")
    window.close()
    assert not window._closing and "wuwa" in window._auto_updating()
    window._quit_from_tray()
    assert window._closing and not window._start("other", "status", silent=True)


def _drain_startup_probes(window) -> None:
    """Let the status probes the window started on creation land before a test seeds statuses.

    A late probe (the real backend: "not installed yet") overwrote the seeded status on a slow
    CI run. The workers have no Qt parent (#2389), so they are found among live QThreads.
    """
    import gc

    from PyQt6 import sip
    from PyQt6.QtCore import QCoreApplication, QThread, QThreadPool

    QThreadPool.globalInstance().waitForDone(5000)
    for obj in gc.get_objects():
        if isinstance(obj, QThread) and not sip.isdeleted(obj) and obj.isRunning():
            obj.wait(5000)
    QCoreApplication.processEvents()


@pytest.fixture
def polling(window, monkeypatch):
    import time

    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(window, "_maybe_start_check_update", window._real_maybe_start_check_update)
    monkeypatch.setattr(window.controller, "is_busy", lambda p: False)
    window.config.data["check_updates"] = True
    window._current_profile = None
    _drain_startup_probes(window)
    for name, data in window.config.profiles.items():
        data["auto_update"] = False
        window._snapshot(name)["status"] = Status("installed", "1")
    seen = []
    monkeypatch.setattr(window, "_start", lambda p, op, **kw: seen.append((p, op)) or True)
    return clock, seen


def test_library_checks_one_at_a_time_and_catches_up_on_show(window, polling):
    clock, seen = polling
    first, second = window.config.profiles
    window._auto_update_tick()
    assert seen == [(first, "check_update")]
    clock[0] += 4
    window._auto_update_tick()
    assert seen[-1] == (second, "check_update")
    clock[0] += 895
    window._auto_update_tick()
    assert len(seen) == 2
    clock[0] += 2
    window.show()
    assert seen.count((first, "check_update")) == 2
    assert seen.count((second, "check_update")) == 1


def test_library_skips_missing_busy_and_running(window, polling, monkeypatch):
    clock, seen = polling
    window._snapshot("wuwa")["status"] = Status("not_installed")
    monkeypatch.setattr(window.controller, "is_busy", lambda p: p == "other")
    window._auto_update_tick()
    assert not seen
    monkeypatch.setattr(window.controller, "is_busy", lambda p: False)
    window._busy["wuwa"] = "launch"
    assert not window._maybe_start_check_update("other")
    window._busy.clear()
    window.config.data["check_updates"] = False
    window._auto_update_tick()
    assert not seen
    window.config.data["check_updates"] = True
    window._auto_update_tick()
    assert seen == [("other", "check_update")]


def test_cached_answer_age_and_offline_backoff(window, polling):
    clock, seen = polling
    window._on_result("wuwa", "check_update", clock[0] - 895)
    assert not window._maybe_start_check_update("wuwa")
    clock[0] += 6
    assert window._maybe_start_check_update("wuwa")
    old = Status("installed", "1", data={"latest_version": "2", "update_available": True})
    window._snapshot("wuwa")["status"] = old
    window._on_failed("wuwa", "check_update", "offline")
    clock[0] += 29
    assert not window._maybe_start_check_update("wuwa")
    assert window._snapshot("wuwa")["status"] is old
    clock[0] += 2
    assert window._maybe_start_check_update("wuwa")
    window._on_failed("wuwa", "check_update", "offline")
    clock[0] += 31
    assert not window._maybe_start_check_update("wuwa")


def test_one_tray_notice_per_version(window, polling, monkeypatch):
    messages = []
    monkeypatch.setattr(window, "_tray", SimpleNamespace(
        showMessage=lambda title, body: messages.append(body), hide=lambda: None
    ))
    window.config.data["keep_in_tray"] = True
    for version in ("2", "2", "3", "2"):
        window._on_result("wuwa", "status", Status(
            "installed", "1", data={"update_available": True, "latest_version": version}
        ))
    assert messages == [f"{window._game_title('wuwa')} has an update"] * 2


def test_play_updates_then_launches_once(window, polling, monkeypatch):
    _, seen = polling
    monkeypatch.setattr(window, "_quick_version", lambda p: "2")
    monkeypatch.setattr(window, "_needs_notice", lambda p: False)
    monkeypatch.setattr(window, "_maybe_offer_quality_cleanup", lambda p: None)
    monkeypatch.setattr("PyQt6.QtWidgets.QMessageBox.exec", lambda *a: pytest.fail("prompt"))
    assert not window._play_current("wuwa")
    assert seen == [("wuwa", "update")]
    assert not window.play_update_banner.isHidden()
    window._on_succeeded("wuwa", "update", 0)
    assert seen == [("wuwa", "update"), ("wuwa", "launch")]
    assert window.play_update_banner.isHidden()
    window._on_succeeded("wuwa", "update", 0)
    assert seen.count(("wuwa", "launch")) == 1


def test_play_after_its_update_asks_about_an_old_runner(window, polling, monkeypatch):
    """The update can be what makes the chosen runner too old (#2609)."""
    _, seen = polling
    monkeypatch.setattr(window, "_quick_version", lambda p: "2")
    monkeypatch.setattr(window, "_needs_notice", lambda p: False)
    monkeypatch.setattr(window, "_maybe_offer_quality_cleanup", lambda p: None)
    monkeypatch.setattr(window, "_confirm_runner", lambda p: False)
    assert not window._play_current("wuwa")
    window._on_succeeded("wuwa", "update", 0)
    assert seen == [("wuwa", "update"), ("wuwa", "status")]


def test_play_update_cancel_wins_even_if_update_finishes(window, polling, monkeypatch):
    _, seen = polling
    stopped = []
    monkeypatch.setattr(window, "_quick_version", lambda p: "2")
    monkeypatch.setattr(window, "_needs_notice", lambda p: False)
    monkeypatch.setattr(window, "_maybe_offer_quality_cleanup", lambda p: None)
    monkeypatch.setattr(window.controller, "cancel", stopped.append)
    monkeypatch.setattr("PyQt6.QtWidgets.QMessageBox.exec", lambda *a: pytest.fail("prompt"))
    assert not window._play_current("wuwa")
    window.play_update_banner.action_button.click()
    assert stopped == ["wuwa"]
    assert window.play_update_banner.isHidden()
    window._on_succeeded("wuwa", "update", 0)
    assert ("wuwa", "launch") not in seen


def test_play_timeout_and_offline_do_not_prompt(window, polling, monkeypatch):
    import threading

    from nadare.gui.main_window_parts import confirm

    wait = threading.Event()
    monkeypatch.setattr(confirm, "PLAY_CHECK_MS", 50)
    monkeypatch.setattr("PyQt6.QtWidgets.QMessageBox.exec", lambda *a: pytest.fail("prompt"))
    monkeypatch.setattr(core_backends, "create", lambda *a, **k: wait.wait(2))
    try:
        assert window._play_current("wuwa")
        assert not wait.is_set()
        monkeypatch.setattr(core_backends, "create", lambda *a, **k: 1 / 0)
        assert window._play_current("other")
    finally:
        wait.set()


def test_play_publishes_answer_with_original_age(window, polling, monkeypatch):
    clock, seen = polling
    status = Status("installed", "1", data={"update_available": True, "latest_version": "2"})
    backend = SimpleNamespace(
        ctx=SimpleNamespace(published_at=clock[0] - 899),
        check_update=lambda: None, status=lambda: status,
    )
    monkeypatch.setattr(core_backends, "create", lambda *a, **kw: backend)
    monkeypatch.setattr(window, "_needs_notice", lambda p: False)
    monkeypatch.setattr("PyQt6.QtWidgets.QMessageBox.exec", lambda *a: pytest.fail("prompt"))
    assert not window._play_current("wuwa")
    assert window._snapshot("wuwa")["status"] is status
    clock[0] += 2
    assert window._version_due("wuwa", clock[0])


def test_other_download_does_not_starve_library(window, polling, monkeypatch):
    clock, seen = polling
    window._auto_updating().add("wuwa")
    monkeypatch.setattr(window.controller, "is_busy", lambda p: p == "wuwa")
    window._auto_update_tick()
    assert ("other", "check_update") in seen


def test_steam_owned_direct_copy_never_contacts_publisher(window, polling, monkeypatch):
    clock, seen = polling
    window._snapshot("wuwa")["status"] = Status("installed", "1", data={"steam_managed": True})
    window._snapshot("other")["status"] = Status("not_installed")
    monkeypatch.setattr(window, "_quick_version", lambda p: pytest.fail("Steam owns this copy"))
    window._poll_versions()
    assert not seen
    assert window._play_current("wuwa")


def test_opted_in_background_check_still_discovers_predownloads(window, polling, monkeypatch):
    modes = []
    window.config.profiles["wuwa"]["auto_update"] = True
    monkeypatch.setattr(window, "_start", lambda p, op, **kw: modes.append(kw["payload"]) or True)
    assert window._maybe_start_check_update("wuwa")
    assert modes == ["game_page"]


@pytest.mark.parametrize("part", ["compressed", "archive", "peak"])
def test_automatic_download_never_credits_negative_estimates(space, tmp_path, part):
    from nadare.core import directdl
    from nadare.core.backends import BackendContext, BackendError
    from nadare.core.events import Cancel

    source = directdl.RemoteFile("data", "https://example.invalid", 256)
    if part == "peak":
        ctx = BackendContext("one", {}, None)
        with space.Guard(ctx, tmp_path, "test", 0) as guard:
            with pytest.raises(BackendError, match="unknown"):
                guard.require(-1)
        return
    if part == "archive":
        archive = directdl.Archive("pack", source, installed_size=-1)
        plan = directdl.Plan("test", "2", archives=(archive,))
        assert space.update_peak(plan, tmp_path, Cancel(), workers=1) is None
    else:
        packed = directdl.RemoteFile("data", source.url, 256, packed=directdl.Packed(size=-1))
        plan = directdl.Plan("test", "2", files=(packed,))
        peak = space.predownload_peak(plan, tmp_path, tmp_path / "cache", Cancel(), [packed])
        assert peak is None


def test_tray_only_rechecks_the_running_game_when_downloads_idle(window, polling):
    _, seen = polling
    window._snapshot("other")["status"] = Status("running", running=True)
    window._refresh_tray_tooltip()
    assert seen == [("other", "status")]
