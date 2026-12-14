# SPDX-License-Identifier: GPL-3.0-or-later
"""A failed update tells the truth: part-way means interrupted, nothing replaced means untouched."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends import direct
from nadare.core import directdl as dd
from nadare.core.backends import BackendError
from nadare.core.events import Cancelled


def _backend(tmp_path, *, installed: bool):
    ctx = make_context(tmp_path, "direct-bd2", {"prefix": str(tmp_path / "pfx")})
    backend = direct.BrownDust2Backend(ctx)
    root = backend.install_dir()
    root.mkdir(parents=True)
    if installed:
        (root / "BrownDust II.exe").write_bytes(b"MZ")
        backend._write_version_file("1.0", "bd2")
    plan = dd.Plan(game_tag="bd2", version="2.0", exe="BrownDust II.exe")
    backend._load_manifest = lambda: plan
    return backend


def _sync_that(monkeypatch, *, progress: bool, error: BaseException):
    """``progress`` means a file was already replaced when the sync failed."""

    def fake(plan, dest, *, emit=None, cancel=None, workers=4, check_workers=None, changed=None):
        if progress:
            changed.set()
        raise error

    monkeypatch.setattr(dd, "sync", fake)


def test_an_update_that_fails_before_replacing_anything_leaves_the_game_playable(
    tmp_path, monkeypatch
):
    backend = _backend(tmp_path, installed=True)
    _sync_that(monkeypatch, progress=False, error=dd.DirectError("could not reach the CDN"))
    with pytest.raises(BackendError, match="Nothing was left half-installed"):
        backend._sync_direct()
    assert not backend._install_incomplete()


def test_an_update_that_fails_after_replacing_a_file_stays_marked_interrupted(
    tmp_path, monkeypatch
):
    backend = _backend(tmp_path, installed=True)
    _sync_that(monkeypatch, progress=True, error=dd.DirectError("disk full"))
    with pytest.raises(BackendError) as caught:
        backend._sync_direct()
    assert backend._install_incomplete()
    text = str(caught.value)
    assert "half-installed" not in text.replace("may be half-installed", "")
    assert "part-way" in text and ("RESUME" in text or "Repair" in text)


def test_a_cancelled_update_after_replacing_a_file_stays_marked_interrupted(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=True)
    _sync_that(monkeypatch, progress=True, error=Cancelled())
    with pytest.raises(Cancelled):
        backend._sync_direct()
    assert backend._install_incomplete()


def test_a_cancelled_update_before_replacing_anything_leaves_the_game_playable(
    tmp_path, monkeypatch
):
    backend = _backend(tmp_path, installed=True)
    _sync_that(monkeypatch, progress=False, error=Cancelled())
    with pytest.raises(Cancelled):
        backend._sync_direct()
    assert not backend._install_incomplete()


def test_a_failed_fresh_install_stays_incomplete_as_before(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=False)
    _sync_that(monkeypatch, progress=False, error=dd.DirectError("could not reach the CDN"))
    with pytest.raises(BackendError):
        backend._sync_direct()
    assert backend._install_incomplete()


def test_a_finished_update_clears_the_marker(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=True)
    monkeypatch.setattr(dd, "sync", lambda *a, **k: {"downloaded": 1, "skipped": 0})
    backend._sync_direct()
    assert not backend._install_incomplete()


def test_the_real_sync_sets_changed_once_a_file_is_replaced(tmp_path, monkeypatch):
    seen = {}

    def fake_download(rf, dest, *, emit=None, cancel=None, pool=None, redirect_allowed=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")

    monkeypatch.setattr(dd, "_download_remote", fake_download)
    files = (dd.RemoteFile("a.bin", "https://example.invalid/a", 1),)
    plan = dd.Plan("T", "1", files=files)
    monkeypatch.setattr(dd, "plan_missing", lambda *a, **k: (list(files), []))
    import threading

    changed = threading.Event()
    dd.sync(plan, tmp_path / "game", workers=1, changed=changed)
    seen["after"] = changed.is_set()
    assert seen["after"]


def test_the_real_sync_leaves_changed_clear_when_nothing_was_replaced(tmp_path, monkeypatch):
    import threading

    def boom(rf, dest, *, emit=None, cancel=None, pool=None, redirect_allowed=None):
        raise dd.DirectError("HTTP 500")

    monkeypatch.setattr(dd, "_download_remote", boom)
    files = (dd.RemoteFile("a.bin", "https://example.invalid/a", 1),)
    plan = dd.Plan("T", "1", files=files)
    monkeypatch.setattr(dd, "plan_missing", lambda *a, **k: (list(files), []))
    changed = threading.Event()
    with pytest.raises(dd.DirectError):
        dd.sync(plan, tmp_path / "game", workers=1, changed=changed)
    assert not changed.is_set()


# ---- #831: an interrupted update says it was an update, also after a restart ---------------
def _killed_mid_update(backend, monkeypatch):
    """The process ends mid-sync (window closed, crash): the except blocks never run."""

    class Killed(BaseException):
        pass

    def fake(plan, dest, *, emit=None, cancel=None, workers=4, check_workers=None, changed=None):
        changed.set()
        raise Killed()

    monkeypatch.setattr(dd, "sync", fake)
    with pytest.raises(Killed):
        backend._sync_direct()


def test_an_interrupted_update_is_remembered_as_an_update(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=True)
    _killed_mid_update(backend, monkeypatch)
    assert backend._interrupted_update() == ("1.0", "2.0")


def test_resuming_an_interrupted_update_keeps_what_it_was(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=True)
    _killed_mid_update(backend, monkeypatch)
    _killed_mid_update(backend, monkeypatch)  # a second try that also stops part-way
    assert backend._interrupted_update() == ("1.0", "2.0")


def test_a_fresh_install_is_not_called_an_update(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=False)
    _killed_mid_update(backend, monkeypatch)
    assert backend._install_incomplete()
    assert backend._interrupted_update() is None


def test_the_status_says_update_interrupted_not_install(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=True)
    _killed_mid_update(backend, monkeypatch)
    message = backend.status().message
    assert "Update interrupted" in message
    assert "latest" in message and "2.0" not in message


def test_a_linked_marker_is_not_read(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=True)
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("sync in progress\nupdate from 0.1 to 9.9\n", encoding="utf-8")
    backend._install_marker_path().symlink_to(elsewhere)
    assert backend._interrupted_update() is None


def test_the_status_marks_an_interrupted_update_for_the_views(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=True)
    _killed_mid_update(backend, monkeypatch)
    assert backend.status().data.get("update_interrupted") is True


def test_an_interrupted_fresh_install_is_not_marked_as_an_update(tmp_path, monkeypatch):
    backend = _backend(tmp_path, installed=False)
    _killed_mid_update(backend, monkeypatch)
    assert not backend.status().data.get("update_interrupted")


def test_interrupted_haoplay_page_2469(qapp):
    from nadare.core.backends import Status
    from nadare.gui.game_view import GameView

    view = GameView()
    view.set_profile("haoplay", {"backend": "direct-gfl2-haoplay"})
    old = "3.0.5388.15383.29578+client-3.0.5388"
    new = "3.0.5388.15706.30356+client-3.0.5388"
    status = Status("not_installed", version=old, data={
        "incomplete": True, "update_interrupted": True,
        "latest_version": new, "update_available": True,
    })
    view.set_status(status)
    view._restore_badge()
    assert view.badge.text() == "UPDATE INTERRUPTED"
    assert view.primary.text() == "RESUME"
    assert "+client-" not in view.version_label.text()
    assert "29578" in view.version_label.text() and "30356" in view.version_label.text()
    assert all(v in view.version_label.toolTip() for v in (old, new))
    assert "nadare:more" in view.notice_label.text()
    for button in (view.update_btn, view.repair_btn):
        assert not button.isEnabled() and "Resume" in button.toolTip()
    view.set_status(Status("not_installed", data={"incomplete": True}))
    assert view.badge.text() == "NOT INSTALLED"
    assert not view.version_label.toolTip()
    view.deleteLater()
