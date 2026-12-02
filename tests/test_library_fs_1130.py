# SPDX-License-Identifier: GPL-3.0-or-later
"""A Wine prefix cannot live on FAT/exFAT or any drive without symbolic links (audit 11-30, #2006).

A library on a USB stick or SD card (exFAT above 32 GB) was accepted. The prefix lives in the
library; there ``ln -s`` fails, ``wineboot`` leaves ``dosdevices/`` empty and hangs, and the
player finds out only after the download. Add library, Add game and Settings now say so first.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from nadare.core import fstype, libraries
from nadare.core.config import Config

MOUNTINFO = (
    "22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n"
    "40 22 8:17 / /mnt/usb\\040stick rw,relatime shared:9 - exfat /dev/sdb1 rw,uid=1000\n"
    "41 22 8:33 / /mnt/old rw shared:10 - vfat /dev/sdc1 rw\n"
    "42 22 8:49 / /mnt/win rw shared:11 - ntfs3 /dev/sdd1 rw\n"
    "43 40 0:50 / /mnt/usb\\040stick/inner rw shared:12 - btrfs /dev/sde1 rw\n"
)


@pytest.fixture
def mounts(tmp_path, monkeypatch):
    table = tmp_path / "mountinfo"
    table.write_text(MOUNTINFO)
    monkeypatch.setattr(fstype, "MOUNTINFO", table)
    return table


def test_the_file_system_comes_from_the_longest_mount_point(mounts):
    assert fstype.fs_type("/home/someone/Games") == "ext4"
    assert fstype.fs_type("/mnt/usb stick/Games/Nadare") == "exfat"  # \040 is a space
    assert fstype.fs_type("/mnt/usb stick/inner/x") == "btrfs"
    assert fstype.fs_type("/mnt/usbx/Games") == "ext4"  # not a prefix of a path part
    assert fstype.fs_type("/mnt/old") == "vfat"


def test_an_unreadable_mount_table_is_no_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(fstype, "MOUNTINFO", tmp_path / "missing")
    assert fstype.fs_type("/anything") is None


def test_fat_and_exfat_are_refused_in_plain_words(mounts):
    reason = fstype.prefix_problem("/mnt/usb stick/Games")
    assert reason and "exFAT" in reason and "Wine prefix" in reason
    assert "FAT" in (fstype.prefix_problem("/mnt/old/Games") or "")
    assert fstype.prefix_problem("/mnt/usb stick/inner/Games") is None


def test_a_folder_that_cannot_hold_links_is_refused(tmp_path, monkeypatch):
    def no_links(*_a, **_k):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(fstype, "fs_type", lambda _p: "fuseblk")
    monkeypatch.setattr(fstype.os, "symlink", no_links)
    reason = fstype.prefix_problem(tmp_path)
    assert reason and "symbolic links" in reason
    assert not list(tmp_path.glob(".nadare-link-probe-*"))


def test_the_probe_leaves_nothing_behind(tmp_path):
    assert fstype.links_work(tmp_path) is True
    assert not list(tmp_path.glob(".nadare-link-probe-*"))
    assert fstype.prefix_problem(tmp_path) is None


def test_a_folder_not_made_yet_is_probed_in_its_nearest_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(fstype, "fs_type", lambda _p: "fuseblk")  # a type that is probed
    probed = []
    real = fstype.os.symlink
    monkeypatch.setattr(
        fstype.os, "symlink", lambda s, d: probed.append(Path(d).parent) or real(s, d)
    )
    assert fstype.prefix_problem(tmp_path / "not" / "yet") is None
    assert probed == [tmp_path]
    assert not (tmp_path / "not").exists()


def test_a_read_only_folder_is_not_called_link_less(tmp_path, monkeypatch):
    def read_only(*_a, **_k):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(fstype.os, "symlink", read_only)
    assert fstype.links_work(tmp_path) is None
    assert fstype.prefix_problem(tmp_path) is None


def test_adding_a_library_on_exfat_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    usb = tmp_path / "usb"
    usb.mkdir()
    monkeypatch.setattr(fstype, "fs_type", lambda p: "exfat" if str(usb) in str(p) else "ext4")
    cfg = Config.load(tmp_path / "config.json")
    with pytest.raises(libraries.LibraryError, match="exFAT"):
        libraries.add_library(cfg, usb)
    assert libraries.add_library(cfg, tmp_path / "fine") == (tmp_path / "fine").resolve()


def test_add_game_refuses_a_prefix_on_exfat(tmp_path, monkeypatch):
    pytest.importorskip("PyQt6.QtWidgets")
    from PyQt6.QtWidgets import QApplication

    from nadare.gui.add_game import AddGameDialog

    QApplication.instance() or QApplication([])
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key.lower()))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    usb = tmp_path / "usb"
    usb.mkdir()
    monkeypatch.setattr(fstype, "fs_type", lambda p: "exfat" if str(usb) in str(p) else "ext4")
    cfg = Config.load(tmp_path / "config.json")
    dialog = AddGameDialog(cfg, data_root=tmp_path / "data", kind="direct-bd2")
    try:
        dialog.location_toggle.click()
        dialog.set_install_dir(str(usb / "Games"))
        assert dialog.create_profile() is None
        assert "exFAT" in dialog.error_label.text()
        assert not Config.load(tmp_path / "config.json").profiles
    finally:
        dialog.deleteLater()


def test_settings_refuses_a_prefix_moved_onto_exfat(tmp_path, monkeypatch):
    pytest.importorskip("PyQt6.QtWidgets")
    from PyQt6.QtWidgets import QApplication, QMessageBox
    from test_1229_settings_folder import _load

    from nadare.gui.settings import SettingsPage

    qapp = QApplication.instance() or QApplication([])
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    shown: list[str] = []
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: shown.append(a[2]))
    usb = tmp_path / "usb"
    usb.mkdir()
    monkeypatch.setattr(fstype, "fs_type", lambda p: "exfat" if str(usb) in str(p) else "ext4")
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile(
        "bd2",
        backend="wine",
        title="Mine",
        exe_name="game.exe",
        install_dir=str(tmp_path / "mine"),
        prefix=str(tmp_path / "pfx"),
    )
    cfg.save()
    page = SettingsPage()
    try:
        from types import SimpleNamespace

        _load(SimpleNamespace(page=page, config=cfg), qapp)
        page._option_widgets["prefix"].setText(str(usb / "pfx"))
        page.save()
    finally:
        page.deleteLater()
        qapp.processEvents()
    assert any("exFAT" in text for text in shown)
    assert Config.load(cfg.path).profiles["bd2"]["prefix"] == str(tmp_path / "pfx")


def test_mount_order_and_similar_names_do_not_confuse_the_lookup(tmp_path, monkeypatch):
    table = tmp_path / "mountinfo"
    table.write_text(
        "50 1 8:1 / /media/sd rw - exfat /dev/mmcblk0p1 rw\n"  # listed before its parent
        "22 1 259:2 / / rw - ext4 /dev/nvme0n1p2 rw\n"
        "51 22 8:2 / /media rw - btrfs /dev/sdf1 rw\n"
    )
    monkeypatch.setattr(fstype, "MOUNTINFO", table)
    assert fstype.fs_type("/media/sd/Games") == "exfat"
    assert fstype.fs_type("/media/sdcard/Games") == "btrfs"  # /media/sd is not its parent
    assert fstype.fs_type("/media") == "btrfs"


@pytest.mark.parametrize("kind", ["ext4", "btrfs", "xfs", "tmpfs"])
def test_a_linux_file_system_is_not_probed_and_the_folder_is_untouched(tmp_path, monkeypatch, kind):
    """Adding a library must not change the user's folder (#1293): no probe where links work."""
    monkeypatch.setattr(fstype, "fs_type", lambda _p: kind)
    monkeypatch.setattr(fstype, "links_work", lambda _p: pytest.fail("probed a Linux file system"))
    assert fstype.prefix_problem(tmp_path) is None


def test_an_unknown_or_fuse_file_system_is_still_probed(tmp_path, monkeypatch):
    probed = []
    monkeypatch.setattr(fstype, "links_work", lambda p: probed.append(p) or True)
    for kind in (None, "fuseblk", "fuse.sshfs", "cifs"):
        monkeypatch.setattr(fstype, "fs_type", lambda _p, k=kind: k)
        assert fstype.prefix_problem(tmp_path) is None
    assert len(probed) == 4
