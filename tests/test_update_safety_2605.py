# SPDX-License-Identifier: GPL-3.0-or-later
"""#2605, #2606: updates never build on a changed file, and Stop is heard while a server stalls."""

from __future__ import annotations

import hashlib
import http.server
import shutil
import threading
import time

import pytest
import test_1400_importmove_copy_recovery as moves
import test_dna_incremental_hdiffz as dna
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends import direct_silverpalace
from nadare.backends.winegame_parts import launching
from nadare.core import directdl as dd
from nadare.core import download as dl
from nadare.core import endfield_shim, flatpakgl, importmove, kuropatch, paths, relocate
from nadare.core.config import Config
from nadare.core.events import Cancel, Cancelled

PAK = "EM/Content/data.pak"


def _dna(tmp_path):
    old, new = dna._make_trees(tmp_path)
    full = (dna.FIX / "hdiffz_dir_full_old.hdiff").read_bytes()
    delta = (dna.FIX / "hdiffz_dir_delta.hdiff").read_bytes()
    server = Server({"/full": full, "/delta": delta})

    def plan(version, name, data, path, unwrap, files):
        archive = dna._archive(name, server.url + path, data, (unwrap,), sum(map(len, files)))
        return dd.Plan("dna", version, archives=(archive,), exe="EM.exe")

    return (
        server,
        plan("1.7 (17002)", "full_17002.hdiff", full, "/full", "hdiff", old.values()),
        plan("1.8 (18001)", "v17002_to_v18001.hdiff", delta, "/delta", "hdiff-delta",
             new.values()),
        new,
    )


def test_a_patch_is_not_applied_on_top_of_a_changed_file(tmp_path):
    server, first, update, _new = _dna(tmp_path)
    dest = tmp_path / "game"
    try:
        dd.sync(first, dest)
        changed = bytearray((dest / PAK).read_bytes())
        changed[20000] ^= 0xFF
        (dest / PAK).write_bytes(changed)
        before = dna._files(dest)
        with pytest.raises(dd.DirectError, match="data.pak was changed after it was installed"):
            dd.sync(update, dest)
        assert dna._files(dest) == before
    finally:
        server.close()


def test_a_patch_still_applies_to_an_install_without_records(tmp_path):
    server, first, update, new = _dna(tmp_path)
    dest = tmp_path / "game"
    try:
        dd.sync(first, dest)
        for record in (dest / dd.STATE_DIR).glob("*.done"):
            record.unlink()
        dd.sync(update, dest)
        assert {name: dna._files(dest)[name] for name in new} == new
    finally:
        server.close()


def test_loose_files_write_no_record_through_a_linked_state_folder(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "game"
    dest.mkdir()
    (dest / dd.STATE_DIR).symlink_to(outside)
    server = Server({"/a": b"data"})
    try:
        md5 = hashlib.md5(b"data").hexdigest()  # noqa: S324
        remote = dd.RemoteFile("a.bin", server.url + "/a", 4, md5=md5)
        with pytest.raises(dd.DirectError, match="symlink"):
            dd.sync(dd.Plan("nte", "1", files=(remote,), prune_files=True), dest)
    finally:
        server.close()
    assert list(outside.iterdir()) == []


def test_a_record_is_not_written_through_a_linked_folder(tmp_path):
    server, _first, _update, _new = _dna(tmp_path)
    server.close()
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "game"
    (dest / dd.STATE_DIR).mkdir(parents=True)
    (dest / dd.STATE_DIR / "packs").symlink_to(outside)
    archive = dd.Archive("packs/a.zip", dd.RemoteFile("a.zip", "https://example.invalid/a", 1))
    with pytest.raises(dd.DirectError, match="link"):
        dd._write_done(dd.Plan("dna", "1", archives=(archive,)), archive, dest, members=[])
    assert list(outside.iterdir()) == []


def test_pruning_does_not_write_through_a_linked_state_folder(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "game").mkdir()
    (tmp_path / "game" / dd.STATE_DIR).symlink_to(outside)
    with pytest.raises(dd.DirectError, match="symlink"):
        dd.prune_dropped_files(dd.Plan("czn", "1"), tmp_path / "game")
    assert list(outside.iterdir()) == []


@pytest.fixture
def stalling():
    """A server that sends half a body and then nothing."""
    stalled, release = threading.Event(), threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"z" * 500)
            self.wfile.flush()
            stalled.set()
            release.wait(20)
            self.close_connection = True

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/file", stalled
    release.set()
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("streamed", [False, True])
def test_stop_ends_a_download_whose_server_went_silent(tmp_path, stalling, streamed):
    url, stalled = stalling
    cancel = Cancel()
    asked = []

    def stop():
        assert stalled.wait(5)
        time.sleep(0.1)
        asked.append(time.monotonic())
        cancel.cancel()

    threading.Thread(target=stop, daemon=True).start()
    pool = dl.HttpClientPool(1)
    with pytest.raises(Cancelled):
        if streamed:
            dl.stream_download(url, tmp_path / "f", pool=pool, timeout=8, cancel=cancel)
        else:
            dl.download(url, tmp_path / "f", timeout=8, cancel=cancel)
    assert time.monotonic() - asked[0] < 3
    assert not (tmp_path / "f").exists()


def test_a_stopped_stream_keeps_the_part_it_could_resume(tmp_path):
    server = Server({"/f": b"0123456789"})
    server.ignore_range = True
    (tmp_path / "f.part").write_bytes(b"01234")
    cancel = Cancel()
    cancel.cancel()
    try:
        with pytest.raises(Cancelled):
            dl.stream_download(
                server.url + "/f", tmp_path / "f", pool=dl.HttpClientPool(1), cancel=cancel
            )
    finally:
        server.close()
    assert (tmp_path / "f.part").read_bytes() == b"01234"


def test_each_launcher_patch_gets_its_whole_time(tmp_path, monkeypatch):
    game = direct_silverpalace.SilverPalaceBackend(
        make_context(tmp_path, "direct-silverpalace", {"prefix": str(tmp_path / "p")})
    )
    game.launcher_patch_wait_seconds = 100
    game.game_closed_grace_seconds = 5
    clock = [0.0]
    # the game runs, a patch of 60 s, the game again, another patch of 60 s, then all is done
    phases = [("game", 10), ("patch", 60), ("game", 10), ("patch", 60), ("none", 60)]

    def phase():
        left = clock[0]
        for name, length in phases:
            if left < length:
                return name
            left -= length
        return "none"

    stopped = []
    monkeypatch.setattr(launching.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(launching, "scan_pids", lambda query: [1] if phase() == "game" else [])
    monkeypatch.setattr(game, "_launcher_patching", lambda query: phase() == "patch")
    monkeypatch.setattr(game, "stop", lambda: stopped.append(phase()))

    class Polls:
        def wait(self, interval):
            clock[0] += interval
            return clock[0] > 300

    game._watch_game_process(Polls(), threading.Event(), query=object())
    assert stopped == ["none"]


def test_saving_a_snapshot_keeps_what_others_saved_since(tmp_path):
    path = tmp_path / "config.json"
    config = Config.load(path)
    config.add_profile("g", backend="wine", title="Old")
    config.save()
    copied = config.snapshot()
    other = Config.load(path)
    other.profile("g")["title"] = "New"
    other.save()
    copied.profile("g")["favourite"] = True
    copied.save()
    saved = Config.load(path).profile("g")
    assert saved["title"] == "New"
    assert saved["favourite"] is True


def test_a_broken_cached_wrapper_is_written_again(tmp_path, monkeypatch):
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path)
    wrapper = tmp_path / "pv-x86_64" / "bin" / "pressure-vessel-unruntime"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_bytes(b"\xff\xfe")
    env = {}
    flatpakgl.apply_pressure_vessel_arch(env)
    assert env["PRESSURE_VESSEL_PREFIX"] == str(tmp_path / "pv-x86_64")
    assert wrapper.read_text() == flatpakgl._PV_UNRUNTIME_WRAPPER


def test_a_failed_launcher_download_leaves_nothing_behind(tmp_path):
    (tmp_path / "pfx" / "drive_c").mkdir(parents=True)

    def dropped(url, dest):
        dest.with_name(dest.name + ".part").write_bytes(b"half")
        raise dl.DownloadError("connection lost")

    with pytest.raises(endfield_shim.ShimError):
        endfield_shim._obtain_games(
            tmp_path / "pfx",
            tmp_path / "data" / "Games.exe",
            fetch_json=lambda url: {
                "exe_url": "https://launcher.hg-cdn.com/CNKz/GryphlineLauncher.exe"
            },
            download=dropped,
            which=lambda name: "/x/7z",
            extract_run=lambda *a, **k: None,
            pin_check=lambda url, path: None,
        )
    assert list((tmp_path / "data").iterdir()) == []


def test_a_copy_is_kept_when_the_original_was_replaced(tmp_path, monkeypatch):
    monkeypatch.setattr(relocate, "_same_device", lambda src, dst: False)
    config, library, install, _prefix = moves._setup(tmp_path)
    move, _journal = moves._killed_after_first_copy(config, library, monkeypatch)
    shutil.rmtree(install)
    install.mkdir()  # another program made the folder again, empty
    notes = importmove.finish_interrupted(Config.load(config.path))
    assert (move.trees[0][2] / "Client" / "game.pak").read_bytes() == b"pak"
    assert move.journal.exists()
    assert "kept" in notes[0]


def test_a_linked_patch_folder_is_replaced_not_followed(tmp_path):
    outside = tmp_path / "outside"
    (outside / "group").mkdir(parents=True)
    (outside / "group" / "keep.txt").write_text("keep")
    link = tmp_path / "game" / dd.STATE_DIR / kuropatch.STAGING
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    old = dd.RemoteFile("a.pak", "", 1, md5="0" * 32)
    group = kuropatch.Group(patch=old, sources=(), outputs=(old,))
    plan = dd.Plan("wuwa", "1", files=(old,))
    kuropatch.apply(kuropatch.PatchPlan(groups=(group,)), plan, tmp_path / "game")
    assert (outside / "group" / "keep.txt").exists()
    assert not link.is_symlink()
