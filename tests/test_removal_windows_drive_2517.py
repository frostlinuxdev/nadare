# SPDX-License-Identifier: GPL-3.0-or-later
"""An Uninstall that a Windows drive refuses says what to do (#2517).

On an NTFS drive mounted through ntfs-3g or ntfs3, deleting a plain file can fail with
EINVAL or EIO when the volume is marked dirty (Windows Fast Startup, an unplug without
eject) or an entry is damaged. The warning used to be the bare ``[Errno 22] Invalid
argument``; it now says the drive needs a check in Windows. The game page also joined the
backend's sentence and the unfinished-Uninstall notice without a full stop.
"""

from __future__ import annotations

import errno
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from nadare.core import removal
from nadare.core.backends import Status


def _err(code: int, path) -> OSError:
    return OSError(code, os.strerror(code), str(path))


@pytest.mark.parametrize("kind", ["fuseblk", "ntfs", "ntfs3", "exfat", "vfat"])
@pytest.mark.parametrize("code", [errno.EINVAL, errno.EIO])
def test_a_windows_drive_refusing_a_delete_names_the_check(tmp_path, monkeypatch, kind, code):
    monkeypatch.setattr(removal.fstype, "fs_type", lambda _p: kind)
    text = removal.removal_failure_text(
        "install_dir", _err(code, tmp_path / "pref_main.json"), tmp_path
    )
    assert text.startswith("could not remove install_dir")
    assert "Windows" in text
    assert "chkdsk" in text
    assert "Fast Startup" in text


def test_a_linux_drive_gets_no_windows_advice(tmp_path, monkeypatch):
    monkeypatch.setattr(removal.fstype, "fs_type", lambda _p: "ext4")
    text = removal.removal_failure_text("install_dir", _err(errno.EINVAL, tmp_path / "f"), tmp_path)
    assert text.startswith("could not remove install_dir")
    assert "chkdsk" not in text


def test_permission_errors_on_a_windows_drive_get_no_chkdsk(tmp_path, monkeypatch):
    # EACCES is the mount's permissions, not damage: a disk check would not help.
    monkeypatch.setattr(removal.fstype, "fs_type", lambda _p: "fuseblk")
    text = removal.removal_failure_text("install_dir", _err(errno.EACCES, tmp_path / "f"), tmp_path)
    assert "chkdsk" not in text


def test_the_uninstall_path_uses_the_plain_text(tmp_path, monkeypatch):
    monkeypatch.setattr(removal.fstype, "fs_type", lambda _p: "fuseblk")
    leftover = removal._leftover_warning(tmp_path / "x", _err(errno.EINVAL, tmp_path / "x"))
    assert "chkdsk" in leftover


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_the_banner_ends_the_backend_sentence_before_the_notice(qapp, tmp_path):
    from nadare.gui.game_view import GameView

    view = GameView()
    try:
        view.set_profile("endfield", {"title": "Arknights: Endfield"})
        view.set_status(
            Status(state="not_installed", message="Arknights: Endfield is not installed yet")
        )
        view.set_unfinished_removal([str(tmp_path / "install")])
        text = view.detail_label.text()
        assert "not installed yet. Uninstall did not finish" in text, text
    finally:
        view.deleteLater()
        qapp.processEvents()
