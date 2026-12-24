# SPDX-License-Identifier: GPL-3.0-or-later
"""Opening a patched game must not stream its files on the GUI thread (#2585)."""

import threading

from nadare.core import externalpatch as ep
from nadare.core.backends import Status
from nadare.core.config import Config

TOOL = ep.CPDD_EN


def _install(root, legacy=False):
    marker = root / TOOL.marker
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"original")
    original = ep.sha256_file(marker)
    marker.write_bytes(b"translated")
    (root / "bundle").write_bytes(b"english")
    record = ep.make_record(
        TOOL, root, tag="test", exe_sha256="a" * 64, game_build="1",
        changed=[TOOL.marker, "bundle"], marker_sha256=original,
    )
    if legacy:
        record = ep.ExternalRecord(TOOL.id, "test", "a" * 64, "1", record.files, original)
    ep.save_record(root, record)


def _spy(monkeypatch):
    calls = []
    original = ep.sha256_file

    def spy(path, **kw):
        calls.append((path.name, threading.get_ident()))
        return original(path, **kw)

    monkeypatch.setattr(ep, "sha256_file", spy)
    return calls


def test_unchanged_files_skip_hash_and_changes_preserve_undo(tmp_path, monkeypatch):
    _install(tmp_path)
    calls = _spy(monkeypatch)

    def state():
        return ep.state(tmp_path, ep.load_record(tmp_path, TOOL.id))

    assert state() == "applied"
    assert not calls
    (tmp_path / "bundle").write_bytes(b"repaired")
    assert state() == "partial"
    assert [name for name, _ in calls] == ["bundle"]
    (tmp_path / TOOL.marker).write_bytes(b"original")
    assert state() == "undone"


def test_old_record_hashes_once_off_thread_on_open(tmp_path, monkeypatch, qtbot):
    from nadare.gui.main_window import MainWindow
    from nadare.gui.workers import BackendController

    root = tmp_path / "game"
    _install(root, legacy=True)
    calls = _spy(monkeypatch)
    gui = threading.get_ident()
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("azur", backend=TOOL.kind)
    cfg.profiles["azur"]["install_dir"] = str(root)
    monkeypatch.setattr(BackendController, "_spawn", lambda *a, **kw: True)
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    window._snapshot("azur")["status"] = Status("installed")
    window.open_game("azur")
    # The window opened the game too, so a second read may be queued: under load it would meet
    # the file half written below, and hash it twice.
    qtbot.waitUntil(
        lambda: window.game._external_state == "applied"
        and not window._snapshot("azur").get("external_reading")
    )
    assert all(thread != gui for _, thread in calls)
    assert len(calls) == 2
    calls.clear()
    assert ep.state(root, ep.load_record(root, TOOL.id)) == "applied"
    assert not calls
    (root / "bundle").write_bytes(b"repair")
    window.open_game("azur")
    assert window.game._external_state == "applied"
    qtbot.waitUntil(lambda: window.game._external_state == "partial")
    assert len(calls) == 1 and calls[0][1] != gui
