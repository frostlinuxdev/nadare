# SPDX-License-Identifier: GPL-3.0-or-later
"""Pinned runner file manifest at install, verified after a startup failure (#2162)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import time
from dataclasses import replace
from pathlib import Path

import pytest
from runner_layout import make_runner

from nadare.core import atomicfile, runner_failures, runners
from nadare.core.events import Event

TAG = "dwproton-11.0-20"
NAME = TAG + "-x86_64"
WIN_DIR = Path("files/lib/wine/x86_64-windows")
WIN32U = WIN_DIR / "win32u.dll"
SHELL32 = WIN_DIR / "shell32.dll"


@pytest.fixture
def root(tmp_path, monkeypatch):
    folder = tmp_path / "runners"
    folder.mkdir()
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: folder)
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    return folder


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Build a small pinned archive with extra DLLs and a symlink, served via fake HTTP."""

    def prepare(*, version: str | None = f"1794581887 {TAG}"):
        src_root = tmp_path / "source"
        if (src_root / NAME).exists():
            import shutil

            shutil.rmtree(src_root / NAME)
        tree = make_runner(src_root / NAME, version=version)
        (tree / WIN32U).write_bytes(b"MZ-win32u-good-bytes")
        (tree / SHELL32).write_bytes(b"MZ-shell32-good-bytes")
        (tree / "files" / "lib" / "liblink.so").symlink_to("wine/x86_64-windows/win32u.dll")
        tar = tmp_path / (NAME + ".tar.xz")
        with tarfile.open(tar, "w:xz") as out:
            out.add(tree, arcname=NAME)
        body = tar.read_bytes()
        spec = replace(
            runners.RUNNERS["dwproton"],
            tested=(TAG, hashlib.sha256(body).hexdigest()),
            pinned_asset=(tar.name, len(body)),
        )
        monkeypatch.setitem(runners.RUNNERS, "dwproton", spec)
        calls: list[str] = []

        def open_archive(url, **kw):
            calls.append(url)
            response = io.BytesIO(body)
            response.getcode = lambda: 200
            response.headers = {"Content-Length": str(len(body))}
            return response

        monkeypatch.setattr(runners.download, "http_open", open_archive)
        return calls

    return prepare


# ---------------------------------------------------------------------------
# manifest written at install
# ---------------------------------------------------------------------------
def test_install_pinned_writes_atomic_manifest_with_size_and_sha256(root, archive, monkeypatch):
    archive()
    atomic_targets: list[Path] = []
    real_write = atomicfile.write

    def spy_write(path, data, **kw):
        atomic_targets.append(Path(path))
        return real_write(path, data, **kw)

    monkeypatch.setattr(atomicfile, "write", spy_write)
    dest = runners.install("dwproton", latest=False)
    manifest_path = dest / runners.FILE_MANIFEST
    assert manifest_path.is_file()
    assert manifest_path in atomic_targets

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = data["files"]
    assert runners.FILE_MANIFEST not in files
    assert "files/lib/liblink.so" not in files  # symlinks are not hashed into the manifest
    for rel in (
        "proton",
        "version",
        "files/bin/wine",
        str(WIN32U),
        str(SHELL32),
    ):
        assert rel in files
        content = (dest / rel).read_bytes()
        assert files[rel] == {
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    assert runners.verify_runner(dest, full=False) == ()
    assert runners.verify_runner(dest, full=True) == ()


# ---------------------------------------------------------------------------
# cheap check vs full check
# ---------------------------------------------------------------------------
def test_cheap_and_full_checks_detect_missing_size_and_byte_damage(root, archive):
    archive()
    dest = runners.install("dwproton", latest=False)

    # One changed byte (same size): cheap check skips content, full check catches it.
    win32u = dest / WIN32U
    original = win32u.read_bytes()
    flipped = bytes([original[0] ^ 0xFF]) + original[1:]
    win32u.write_bytes(flipped)
    assert runners.verify_runner(dest, full=False) == ()
    assert runners.verify_runner(dest, full=True) == (str(WIN32U),)

    # Wrong size: both cheap and full check catch it.
    win32u.write_bytes(original + b"extra")
    assert runners.verify_runner(dest, full=False) == (str(WIN32U),)
    assert runners.verify_runner(dest, full=True) == (str(WIN32U),)

    # Missing file: both cheap and full check catch it.
    win32u.write_bytes(original)
    (dest / SHELL32).unlink()
    assert runners.verify_runner(dest, full=False) == (str(SHELL32),)
    assert runners.verify_runner(dest, full=True) == (str(SHELL32),)


# ---------------------------------------------------------------------------
# never reads files outside the runner folder
# ---------------------------------------------------------------------------
def test_checks_never_read_files_outside_runner_folder(root, archive, tmp_path):
    archive()
    dest = runners.install("dwproton", latest=False)

    # 1. File replaced with a symlink to an outside file that has identical bytes.
    outside = tmp_path / "outside.dll"
    outside.write_bytes((dest / WIN32U).read_bytes())
    (dest / WIN32U).unlink()
    (dest / WIN32U).symlink_to(outside)
    assert runners.verify_runner(dest, full=False) == (str(WIN32U),)
    assert runners.verify_runner(dest, full=True) == (str(WIN32U),)
    # Restore regular file for next check.
    (dest / WIN32U).unlink()
    (dest / WIN32U).write_bytes(outside.read_bytes())

    # 2. Intermediate directory replaced with a symlink to an outside tree with identical files.
    outside_lib = tmp_path / "outside_lib"
    import shutil

    shutil.copytree(dest / "files" / "lib", outside_lib, symlinks=True)
    shutil.rmtree(dest / "files" / "lib")
    (dest / "files" / "lib").symlink_to(outside_lib)
    assert str(WIN32U) in runners.verify_runner(dest, full=False)
    assert str(WIN32U) in runners.verify_runner(dest, full=True)


def test_checks_reject_traversal_and_symlinked_manifest(root, archive, tmp_path):
    archive()
    dest = runners.install("dwproton", latest=False)

    # 1. Traversal entry in manifest pointing to a real outside file next to the runner.
    escape = root / "secret.txt"
    escape.write_bytes(b"secret")
    manifest = dest / runners.FILE_MANIFEST
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["files"]["../secret.txt"] = {
        "size": len(b"secret"),
        "sha256": hashlib.sha256(b"secret").hexdigest(),
    }
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    assert "../secret.txt" in runners.verify_runner(dest, full=False)
    assert "../secret.txt" in runners.verify_runner(dest, full=True)

    # 2. Manifest itself replaced with a symlink to an outside manifest.
    outside_manifest = tmp_path / "outside-manifest.json"
    outside_manifest.write_text(json.dumps({"version": 1, "files": {}}), encoding="utf-8")
    manifest.unlink()
    manifest.symlink_to(outside_manifest)
    assert runners.verify_runner(dest, full=False) == (runners.FILE_MANIFEST,)
    assert runners.verify_runner(dest, full=True) == (runners.FILE_MANIFEST,)


# ---------------------------------------------------------------------------
# runner installed before this change (no manifest)
# ---------------------------------------------------------------------------
def test_runner_without_manifest_is_not_treated_as_damaged(root, monkeypatch):
    legacy = make_runner(root / NAME, version=f"1794581887 {TAG}")
    assert not (legacy / runners.FILE_MANIFEST).exists()
    assert runners.verify_runner(legacy, full=False) == ()
    assert runners.verify_runner(legacy, full=True) == ()

    runner_failures.record_result("game_a", TAG, "failure", wine_crash=True)
    monkeypatch.setattr(runners, "install", lambda *a, **kw: pytest.fail("re-downloaded legacy"))
    assert runners.ensure_pinned("dwproton") == legacy
    assert not runners.needs_full_check(legacy)


# ---------------------------------------------------------------------------
# startup Wine crash and several-games failure trigger one-time full check + re-download
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("damage", ["byte", "missing"])
def test_startup_wine_crash_triggers_full_check_and_redownload(root, archive, damage):
    calls = archive()
    dest = runners.ensure_pinned("dwproton")
    assert len(calls) == 1

    target = dest / (WIN32U if damage == "byte" else SHELL32)
    original = target.read_bytes()
    if damage == "byte":
        target.write_bytes(bytes([original[0] ^ 0x01]) + original[1:])
    else:
        target.unlink()

    # Before any failure, ensure_pinned does not hash on every launch.
    if damage == "byte":
        assert runners.ensure_pinned("dwproton") == dest
        assert len(calls) == 1

    # Startup Wine crash requests a one-time full check.
    runner_failures.record_result("game_a", TAG, "failure", wine_crash=True)
    assert runners.needs_full_check(dest)

    events: list[Event] = []
    repaired = runners.ensure_pinned("dwproton", emit=events.append)
    assert repaired == dest
    assert len(calls) == 2
    assert target.read_bytes() == original
    assert any("failed file check" in e.message and target.name in e.message for e in events)
    assert not runners.needs_full_check(dest)

    # Next launch does not re-download.
    assert runners.ensure_pinned("dwproton") == dest
    assert len(calls) == 2


def test_several_games_failure_triggers_full_check_and_redownload(root, archive):
    calls = archive()
    dest = runners.ensure_pinned("dwproton")
    assert len(calls) == 1

    win32u = dest / WIN32U
    original = win32u.read_bytes()
    win32u.write_bytes(bytes([original[0] ^ 0x01]) + original[1:])

    # One game failing without a Wine crash is not enough.
    assert not runner_failures.record_result("game_a", TAG, "failure")
    assert not runners.needs_full_check(dest)
    assert runners.ensure_pinned("dwproton") == dest
    assert len(calls) == 1

    # Second distinct game failing triggers #1733's record and requests a full check.
    assert runner_failures.record_result("game_b", TAG, "failure")
    assert runners.needs_full_check(dest)

    assert runners.ensure_pinned("dwproton") == dest
    assert len(calls) == 2
    assert win32u.read_bytes() == original
    assert not runners.needs_full_check(dest)


def test_full_check_runs_only_once_for_intact_runner_never_every_launch(
    root, archive, monkeypatch
):
    calls = archive()
    dest = runners.ensure_pinned("dwproton")
    assert len(calls) == 1

    verify_calls: list[bool] = []
    real_verify = runners.verify_runner

    def spy_verify(path, *, full=False, cancel=None):
        verify_calls.append(full)
        return real_verify(path, full=full, cancel=cancel)

    monkeypatch.setattr(runners, "verify_runner", spy_verify)

    # Normal launch: no sha256 check.
    assert runners.ensure_pinned("dwproton") == dest
    assert verify_calls == []

    # After a startup Wine crash: full check runs once, finds intact runner, no re-download.
    runner_failures.record_result("game_a", TAG, "failure", wine_crash=True)
    assert runners.ensure_pinned("dwproton") == dest
    assert verify_calls == [True]
    assert len(calls) == 1

    # Next launch (and even a repeat crash without a success): does not run full check again.
    assert runners.ensure_pinned("dwproton") == dest
    runner_failures.record_result("game_a", TAG, "failure", wine_crash=True)
    assert runners.ensure_pinned("dwproton") == dest
    assert verify_calls == [True]

    # After a successful session, a future startup crash can trigger a fresh check.
    runner_failures.record_result("game_a", TAG, "success")
    runner_failures.record_result("game_a", TAG, "failure", wine_crash=True)
    assert runners.ensure_pinned("dwproton") == dest
    assert verify_calls == [True, True]


def test_gui_startup_wine_crash_requests_full_check(root, archive):
    from PyQt6.QtWidgets import QApplication

    from nadare.gui.game_view import GameView

    archive()
    dest = runners.ensure_pinned("dwproton")
    app = QApplication.instance() or QApplication([])
    page = GameView()
    page._failure_choice = lambda *a, **kw: "close"
    try:
        page.set_profile("game_a", {"backend": "wine", "title": "Game A"})
        page.set_busy("launch")
        page.append_event(
            Event(
                "log",
                "runner",
                data={"runner": TAG, "runner_default": TAG, "runner_recommended": True},
            )
        )
        page.append_event(
            Event(
                "log",
                "wine: Unhandled page fault on read access to 0000000000000000 at address "
                "0000000140001000 (thread 0024), starting debugger...",
            )
        )
        page.append_event(
            Event("log", "PE\t0000000140000000-000000014000e000\tDeferred        win32u.dll")
        )
        page._last_step_at = time.monotonic() - 3
        page.finish("launch", 5)
    finally:
        page.deleteLater()
        app.processEvents()

    assert runners.needs_full_check(dest)


def test_winegame_ensure_default_runner_runs_pending_full_check(root, archive):
    from nadare.backends.winegame_parts.runner import RunnerMixin

    calls = archive()
    dest = runners.ensure_pinned("dwproton")
    assert len(calls) == 1

    win32u = dest / WIN32U
    original = win32u.read_bytes()
    win32u.write_bytes(bytes([original[0] ^ 0x01]) + original[1:])
    runner_failures.record_result("game_a", TAG, "failure", wine_crash=True)

    events: list[Event] = []

    class Dummy(RunnerMixin):
        kind = "direct-endfield"

        def __init__(self):
            class Ctx:
                profile = {}
                config = None
                cancel = None

                @staticmethod
                def emit(ev):
                    events.append(ev)

            self.ctx = Ctx()
            self._runner_setup_error = None

        def runner_id(self):
            return ""

        def _wanted_family(self):
            return "dwproton"

    Dummy()._ensure_default_runner(strict=True)
    assert len(calls) == 2
    assert win32u.read_bytes() == original
    assert not any("one-time download" in e.message for e in events)
