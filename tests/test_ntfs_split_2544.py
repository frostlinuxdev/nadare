# SPDX-License-Identifier: GPL-3.0-or-later
"""#2544: an NTFS drive holds game files only, with the Wine prefix in the Default library.

The in-kernel ``ntfs``/``ntfs3`` drivers and ntfs-3g without ``windows_names`` accept the link
probe, so NTFS used to pass the prefix checks and the #2517 split was never offered there.
Nadare now knows NTFS by its mount type, or for FUSE mounts by udev's ``ID_FS_TYPE`` of the
source device. A new game on NTFS is split or not added; the split prefix goes only in the
Default library (Nadare's own folder). Prefixes already on NTFS keep working.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QDialog

from nadare.core import execmount, flatpakfs, fstype, libraries, pairedstorage, paths, prefixguard
from nadare.core.config import Config
from nadare.gui.add_game import AddGameDialog
from nadare.gui.quick_install import QuickInstallDialog


def _mountinfo(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "mountinfo"
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


def _udev(tmp_path: Path, device: str, fs: str | None) -> Path:
    root = tmp_path / "udev-data"
    root.mkdir(exist_ok=True)
    if fs is not None:
        (root / f"b{device}").write_text(
            f"S:disk/by-uuid/0000\nE:ID_FS_USAGE=filesystem\nE:ID_FS_TYPE={fs}\n",
            encoding="utf-8",
        )
    return root


_ROOT = "22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw"


def _line(point: Path, kind: str, device: str, source: str = "/dev/sdb1") -> str:
    return f"40 22 {device} / {point} rw,relatime shared:9 - {kind} {source} rw"


# ---- fstype.is_ntfs ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["ntfs", "ntfs3"])
def test_is_ntfs_kernel_drivers(tmp_path, monkeypatch, kind):
    drive = tmp_path / "drive"
    drive.mkdir()
    mounts = _mountinfo(tmp_path, [_ROOT, _line(drive, kind, "8:17")])
    monkeypatch.setattr(fstype, "MOUNTINFO", mounts)
    monkeypatch.setattr(fstype, "UDEV_DATA", _udev(tmp_path, "8:17", None))
    assert fstype.is_ntfs(drive / "Games" / "Not yet made") is True


def test_is_ntfs_fuseblk_reads_udev_fs_type(tmp_path, monkeypatch):
    ntfs, exfat, unknown = tmp_path / "ntfs", tmp_path / "exfat", tmp_path / "unknown"
    for folder in (ntfs, exfat, unknown):
        folder.mkdir()
    monkeypatch.setattr(
        fstype,
        "MOUNTINFO",
        _mountinfo(
            tmp_path,
            [
                _ROOT,
                _line(ntfs, "fuseblk", "8:17"),
                _line(exfat, "fuseblk", "8:33", "/dev/sdc1"),
                _line(unknown, "fuseblk", "8:49", "/dev/sdd1"),
            ],
        ),
    )
    udev = _udev(tmp_path, "8:17", "ntfs")
    _udev(tmp_path, "8:33", "exfat")
    monkeypatch.setattr(fstype, "UDEV_DATA", udev)
    assert fstype.is_ntfs(ntfs) is True
    assert fstype.is_ntfs(exfat) is False
    # No udev record (a sandbox without /run/udev): not known to be NTFS, so nothing changes.
    assert fstype.is_ntfs(unknown) is False
    assert pairedstorage.is_game_files_only_drive(ntfs)
    assert pairedstorage.is_game_files_only_drive(exfat)
    assert not pairedstorage.is_game_files_only_drive(unknown)


@pytest.mark.parametrize("kind", ["fuse.ntfs-3g", "fuse.lowntfs-3g"])
def test_is_ntfs_named_fuse_drivers(tmp_path, monkeypatch, kind):
    drive = tmp_path / "drive"
    drive.mkdir()
    mounts = _mountinfo(tmp_path, [_ROOT, _line(drive, kind, "0:61")])
    monkeypatch.setattr(fstype, "MOUNTINFO", mounts)
    monkeypatch.setattr(fstype, "UDEV_DATA", _udev(tmp_path, "0:61", None))
    assert fstype.is_ntfs(drive) is True


def test_is_ntfs_false_for_linux_drives_and_unreadable_mount_table(tmp_path, monkeypatch):
    monkeypatch.setattr(fstype, "MOUNTINFO", _mountinfo(tmp_path, [_ROOT]))
    monkeypatch.setattr(fstype, "UDEV_DATA", _udev(tmp_path, "259:2", "ntfs"))
    # ext4 is never NTFS, even if a udev record says otherwise.
    assert fstype.is_ntfs(tmp_path) is False
    monkeypatch.setattr(fstype, "MOUNTINFO", tmp_path / "missing")
    assert fstype.is_ntfs(tmp_path) is False


def test_is_ntfs_uses_the_innermost_mount(tmp_path, monkeypatch):
    outer, inner = tmp_path / "outer", tmp_path / "outer" / "inner"
    inner.mkdir(parents=True)
    monkeypatch.setattr(
        fstype,
        "MOUNTINFO",
        _mountinfo(tmp_path, [_ROOT, _line(outer, "ntfs3", "8:17"), _line(inner, "ext4", "8:18")]),
    )
    monkeypatch.setattr(fstype, "UDEV_DATA", _udev(tmp_path, "8:17", "ntfs"))
    assert fstype.is_ntfs(outer / "x") is True
    assert fstype.is_ntfs(inner / "x") is False


# ---- the rule: NTFS holds game files only ------------------------------------------------------


def _ntfs_with_links(monkeypatch, folder: Path) -> None:
    """A kernel-driver NTFS mount: links and ``c:`` work, so the link probe passes."""
    inside = lambda p: Path(p).expanduser().resolve().is_relative_to(folder.resolve())  # noqa: E731
    monkeypatch.setattr(fstype, "is_ntfs", lambda p: inside(p))
    monkeypatch.setattr(fstype, "fs_type", lambda p: "ntfs3" if inside(p) else "ext4")
    monkeypatch.setattr(fstype, "links_work", lambda p: True)


def test_ntfs_is_game_files_only_even_where_links_work(tmp_path, monkeypatch):
    drive, linux = tmp_path / "ntfs", tmp_path / "linux"
    drive.mkdir()
    linux.mkdir()
    _ntfs_with_links(monkeypatch, drive)
    assert pairedstorage.is_game_files_only_drive(drive) is True
    assert pairedstorage.is_game_files_only_drive(drive / "Nadare", library=True) is True
    assert pairedstorage.is_game_files_only_drive(linux) is False


def test_ntfs_game_files_still_need_a_usable_drive(tmp_path, monkeypatch):
    drive = tmp_path / "ntfs"
    drive.mkdir()
    _ntfs_with_links(monkeypatch, drive)
    monkeypatch.setattr(fstype, "write_problem", lambda p: "read-only")
    assert pairedstorage.is_game_files_only_drive(drive) is False
    monkeypatch.setattr(fstype, "write_problem", lambda p: None)
    monkeypatch.setattr(execmount, "noexec_mount", lambda p: Path(p))
    assert pairedstorage.is_game_files_only_drive(drive) is False
    monkeypatch.setattr(execmount, "noexec_mount", lambda p: None)
    monkeypatch.setattr(flatpakfs, "unreachable_reason", lambda p: "outside the sandbox")
    assert pairedstorage.is_game_files_only_drive(drive) is False


def test_new_prefix_on_ntfs_refused_saved_one_keeps_working(tmp_path, monkeypatch):
    prefix = tmp_path / "ntfs" / "Nadare" / "Game" / "prefix"
    prefix.mkdir(parents=True)
    _ntfs_with_links(monkeypatch, tmp_path / "ntfs")
    reason = prefixguard.destination_problem(prefix)
    assert reason is not None and "NTFS" in reason and "Linux drive" in reason
    library_reason = prefixguard.destination_problem(tmp_path / "ntfs" / "Nadare", library=True)
    assert library_reason is not None and "NTFS" in library_reason
    # A game that already has its prefix there still starts.
    assert prefixguard.destination_problem(prefix, saved=True) is None
    prefixguard.require_usable(prefix)
    assert pairedstorage.check_prefix_library(tmp_path / "ntfs", needed_bytes=0) is not None


def test_ntfs_library_is_added_as_game_files_only(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    drive = tmp_path / "ntfs"
    drive.mkdir()
    _ntfs_with_links(monkeypatch, drive)
    with pytest.raises(libraries.LibraryError, match="NTFS"):
        libraries.add_library(cfg, drive)
    libraries.add_library(cfg, drive, allow_game_files_only=True)
    assert libraries.library_role(cfg, drive) == "game_files"


def test_split_prefix_goes_only_in_the_default_library(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    linux = tmp_path / "linux"
    linux.mkdir()
    libraries.add_library(cfg, linux)
    default = libraries.default_root()
    default.mkdir(parents=True, exist_ok=True)
    assert pairedstorage.check_prefix_library(default, is_default=True, needed_bytes=0) is None
    # The Default library on NTFS: another Linux library is never used instead.
    _ntfs_with_links(monkeypatch, default)
    assert pairedstorage.check_prefix_library(default, is_default=True, needed_bytes=0) is not None


# ---- Add game ------------------------------------------------------------------------------


def _add_dialog(tmp_path, monkeypatch, qtbot, kind="direct-silverpalace", *, other_lib=True):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    if other_lib:
        linux = tmp_path / "linux_lib"
        linux.mkdir()
        libraries.add_library(cfg, linux)
    drive = tmp_path / "ntfs_drive"
    drive.mkdir()
    _ntfs_with_links(monkeypatch, drive)
    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind=kind)
    qtbot.addWidget(dialog)
    dialog.set_install_dir(str(drive))
    return cfg, drive, dialog


def test_add_game_on_ntfs_splits_with_prefix_in_default(tmp_path, monkeypatch, qtbot):
    cfg, drive, dialog = _add_dialog(tmp_path, monkeypatch, qtbot)
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())
    # The split is the only way onto this drive: it is ticked, and only the Default is offered.
    assert dialog.split_checkbox.isChecked() is True
    assert "Default library" in dialog.split_checkbox.text()
    combo = dialog.split_prefix_combo
    assert [combo.itemData(i)[1] for i in range(combo.count())] == [True]
    assert not hasattr(dialog, "split_prefix_browse")
    name = dialog.create_profile()
    assert name is not None
    layout = pairedstorage.active_layout(cfg.profiles[name])
    assert layout is not None
    assert layout.install.path.is_relative_to(drive.resolve())
    assert layout.prefix.path == (paths.profiles_dir() / name / "prefix").resolve()
    assert libraries.library_role(cfg, drive) == "game_files"


def test_add_game_unticked_on_ntfs_adds_nothing(tmp_path, monkeypatch, qtbot):
    cfg, _drive, dialog = _add_dialog(tmp_path, monkeypatch, qtbot)
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())
    dialog.split_checkbox.setChecked(False)
    assert dialog.create_profile() is None
    assert "NTFS" in dialog.error_label.text()
    assert not cfg.profiles


def test_add_game_default_unusable_never_uses_another_library(tmp_path, monkeypatch, qtbot):
    real = pairedstorage.check_prefix_library

    def default_full(root, *, is_default=False, needed_bytes=pairedstorage.PREFIX_MIN_FREE_BYTES):
        if is_default:
            return "Not enough free space for the Wine prefix"
        return real(root, is_default=is_default, needed_bytes=needed_bytes)

    monkeypatch.setattr(pairedstorage, "check_prefix_library", default_full)
    cfg, _drive, dialog = _add_dialog(tmp_path, monkeypatch, qtbot)
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())
    assert dialog.split_prefix_combo.count() == 0
    assert "Default library" in dialog.split_note.text()
    assert dialog.create_profile() is None
    assert not cfg.profiles


def test_add_game_no_split_on_ntfs_for_whole_on_linux_kinds(tmp_path, monkeypatch, qtbot):
    cfg, _drive, dialog = _add_dialog(tmp_path, monkeypatch, qtbot, kind="launcher-nikke")
    qtbot.wait(200)
    assert dialog.split_box.isHidden() is True
    assert dialog.create_profile() is None
    assert "NTFS" in dialog.error_label.text()
    assert not cfg.profiles


# ---- Settings: Move ------------------------------------------------------------------------------


def _settings_game(tmp_path, monkeypatch, qtbot):
    from nadare.core import relocate
    from nadare.gui.settings import SettingsPage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    cfg = Config.load(tmp_path / "config.json")
    drive = tmp_path / "ntfs_drive"
    install_dir = drive / "ExistingSilverPalace"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"exe")
    prefix_dir = tmp_path / "old_prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)
    linux = tmp_path / "linux_lib"
    linux.mkdir()
    libraries.add_library(cfg, linux)
    _ntfs_with_links(monkeypatch, drive)
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)
    cfg.add_profile(
        "silverpalace",
        backend="direct-silverpalace",
        title="Silver Palace",
        install_dir=str(install_dir),
        prefix=str(prefix_dir),
    )
    cfg.save()
    page = SettingsPage()
    qtbot.addWidget(page)
    page.load(cfg, "silverpalace")
    page._game_idle = True
    return cfg, page


def test_settings_move_of_ntfs_game_puts_prefix_in_default_without_asking_where(
    tmp_path, monkeypatch, qtbot
):
    from PyQt6.QtWidgets import QFileDialog, QMessageBox

    from nadare.gui import library_picker

    cfg, page = _settings_game(tmp_path, monkeypatch, qtbot)
    confirmed: list[str] = []
    monkeypatch.setattr(page, "_confirm_moved", lambda text: confirmed.append(text))
    monkeypatch.setattr(
        library_picker.LibraryPicker, "exec", lambda *a: pytest.fail("asked for a library")
    )
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *a, **k: pytest.fail("asked for a folder")
    )
    def confirm(_parent, _title, message):
        assert "recommend a Linux drive" in message
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a, **k: pytest.fail(f"unexpected warning: {a}")
    )
    page._move_prefix()
    qtbot.waitUntil(lambda: not page._moving, timeout=5000)
    qtbot.waitUntil(lambda: len(confirmed) == 1, timeout=5000)
    profile = cfg.profiles["silverpalace"]
    assert pairedstorage.is_paired(profile) is True
    assert Path(profile["prefix"]) == (paths.profiles_dir() / "silverpalace" / "prefix").resolve()


# ---- Store (Quick Install) -------------------------------------------------------------------


def test_quick_install_split_note_follows_the_library(qtbot):
    offers = {"/mnt/win": "Game files go in this library, the Wine prefix in the Default library."}
    dialog = QuickInstallDialog(
        "Game",
        notice="",
        describe=lambda chosen: (chosen or "/home/me/Games", "1 GB free", ""),
        libraries=[("Default library", ""), ("/mnt/win", "/mnt/win")],
        split_offer=lambda chosen: offers.get(chosen or "", ""),
    )
    qtbot.addWidget(dialog)
    assert dialog.split_note.isHidden() is True
    assert dialog.split_chosen is False
    dialog.library_combo.setCurrentIndex(1)
    # No tick box: on this drive the split is the only way.
    assert dialog.split_note.isHidden() is False
    assert "Wine prefix" in dialog.split_note.text()
    assert dialog.split_chosen is True
    dialog.library_combo.setCurrentIndex(0)
    assert dialog.split_note.isHidden() is True
    assert dialog.split_chosen is False


@pytest.fixture
def window(tmp_path, qtbot, monkeypatch):
    from nadare.gui.main_window import MainWindow

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.delenv("NADARE_ASSUME_NOTICES", raising=False)  # show the install dialog
    config = Config.load(tmp_path / "config.json")
    win = MainWindow(config)
    qtbot.addWidget(win)
    yield win
    win.close()


def _store_ntfs_library(tmp_path, window, monkeypatch, *, older_full: bool) -> Path:
    drive = tmp_path / "ntfs_drive"
    drive.mkdir()
    _ntfs_with_links(monkeypatch, drive)
    libraries.add_library(window.config, drive, allow_game_files_only=True)
    if older_full:
        # Added by an older Nadare, which took NTFS with working links as a full library.
        for entry in window.config.data[libraries.CONFIG_KEY]:
            if isinstance(entry, dict) and Path(entry.get("path", "")).resolve() == drive:
                entry.pop("role", None)
        assert libraries.library_role(window.config, drive) == "full"
    window.config.save()
    return drive.resolve()


@pytest.mark.parametrize("older_full", [False, True])
def test_store_install_on_ntfs_library_always_splits(tmp_path, window, monkeypatch, older_full):
    drive = _store_ntfs_library(tmp_path, window, monkeypatch, older_full=older_full)
    seen: list[QuickInstallDialog] = []

    def accept(dialog):
        seen.append(dialog)
        index = dialog.library_combo.findData(str(drive))
        assert index >= 0, "the NTFS library is offered for a game that can split"
        dialog.library_combo.setCurrentIndex(index)
        assert dialog.split_note.isHidden() is False
        assert "Default library" in dialog.split_note.text()
        return QDialog.DialogCode.Accepted

    starts: list[tuple] = []
    monkeypatch.setattr(QuickInstallDialog, "exec", accept)
    monkeypatch.setattr(window, "_start", lambda *a, **k: starts.append(a))
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    window._store_install("direct-silverpalace")
    assert len(seen) == 1
    installs = [args for args in starts if args[1] == "install"]
    assert len(installs) == 1
    name = installs[0][0]
    profile = window.config.profiles[name]
    layout = pairedstorage.active_layout(profile)
    assert layout is not None
    assert layout.install.path.is_relative_to(drive)
    assert layout.prefix.path == (paths.profiles_dir() / name / "prefix").resolve()


def test_store_hides_ntfs_libraries_from_whole_on_linux_games(tmp_path, window, monkeypatch):
    drive = _store_ntfs_library(tmp_path, window, monkeypatch, older_full=True)
    folders = [folder for _label, folder in window._library_choices("launcher-nikke")]
    assert str(drive) not in folders
    assert "" in folders  # the Default library
    folders = [folder for _label, folder in window._library_choices("direct-silverpalace")]
    assert str(drive) in folders


def test_store_install_on_linux_library_has_no_split(tmp_path, window, monkeypatch):
    linux = tmp_path / "linux"
    linux.mkdir()
    libraries.add_library(window.config, linux)
    seen: list[bool] = []

    def accept(dialog):
        dialog.library_combo.setCurrentIndex(dialog.library_combo.findData(str(linux.resolve())))
        seen.append(dialog.split_note.isHidden())
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(QuickInstallDialog, "exec", accept)
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    window._store_install("direct-silverpalace")
    assert seen == [True]


# ---- a game set up before #2544 with its Wine prefix on NTFS: remove, then add again ----------


def _page(tmp_path, monkeypatch, qtbot, backend: str, prefix: Path):
    from nadare.gui.game_view import GameView

    drive = tmp_path / "ntfs_drive"
    drive.mkdir(exist_ok=True)
    _ntfs_with_links(monkeypatch, drive)
    view = GameView()
    qtbot.addWidget(view)
    view.set_profile("silverpalace", {
        "backend": backend, "title": "Silver Palace", "prefix": str(prefix),
        "install_dir": str(drive / "Silver Palace"),
    })
    return view


def test_game_page_offers_removal_when_the_prefix_is_on_ntfs(tmp_path, monkeypatch, qtbot):
    view = _page(tmp_path, monkeypatch, qtbot, "direct-silverpalace",
                 tmp_path / "ntfs_drive" / "Silver Palace" / "prefix")
    assert not view.ntfs_banner.isHidden()
    text = view.ntfs_banner_label.text()
    assert "Windows (NTFS)" in text and "Default library" in text
    with qtbot.waitSignal(view.remove_prefix_requested) as sent:
        view.ntfs_remove_button.click()
    assert sent.args == ["silverpalace"]


def test_game_page_whole_on_linux_game_is_told_to_use_a_linux_drive(tmp_path, monkeypatch, qtbot):
    view = _page(tmp_path, monkeypatch, qtbot, "launcher-nikke",
                 tmp_path / "ntfs_drive" / "NIKKE" / "prefix")
    assert not view.ntfs_banner.isHidden()
    assert "Linux drive" in view.ntfs_banner_label.text()
    assert "Default library" not in view.ntfs_banner_label.text()


def test_game_page_has_no_ntfs_banner_for_a_linux_prefix(tmp_path, monkeypatch, qtbot):
    view = _page(tmp_path, monkeypatch, qtbot, "direct-silverpalace",
                 tmp_path / "linux" / "silverpalace" / "prefix")
    assert view.ntfs_banner.isHidden()


def test_ntfs_banner_opens_remove_with_only_the_prefix_ticked(tmp_path, window, monkeypatch):
    drive = tmp_path / "ntfs_drive"
    drive.mkdir()
    _ntfs_with_links(monkeypatch, drive)
    window.config.profiles["silverpalace"] = {
        "backend": "direct-silverpalace", "title": "Silver Palace",
        "prefix": str(drive / "Silver Palace" / "prefix"),
        "install_dir": str(drive / "Silver Palace" / "install"),
    }
    calls = []
    monkeypatch.setattr(window, "_on_remove_requested",
                        lambda profile, preselect=frozenset(): calls.append((profile, preselect)))
    window.open_game("silverpalace")
    assert not window.game.ntfs_banner.isHidden()
    window.game.ntfs_remove_button.click()
    assert calls == [("silverpalace", frozenset({"prefix"}))]


# #2555: decide new splits by the current drive, never by prefix errors or an old role.
@pytest.mark.parametrize("kind", ["ext4", "btrfs", "fuseblk"])
def test_prefix_error_never_offers_a_linux_split(tmp_path, monkeypatch, qtbot, kind):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    cfg = Config.load(tmp_path / "config.json")
    drive = tmp_path / "games"
    drive.mkdir()
    monkeypatch.setattr(fstype, "fs_type", lambda p: kind)
    monkeypatch.setattr(fstype, "links_work", lambda p: False)
    advice = prefixguard.ownership_hint(drive) if kind == "ext4" else prefixguard.colon_hint(drive)
    monkeypatch.setattr(
        prefixguard, "destination_problem",
        lambda p, **kw: advice if Path(p).is_relative_to(drive) else None,
    )
    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(drive)
    qtbot.waitUntil(lambda: dialog._split_probe is not None)
    assert dialog.split_box.isHidden()
    assert not pairedstorage.is_game_files_only_drive(drive)
    assert dialog.create_profile() is None
    assert advice in dialog.error_label.text()
    with pytest.raises(libraries.LibraryError) as error:
        libraries.add_library(cfg, drive, allow_game_files_only=True)
    assert str(error.value) == advice
    assert not cfg.profiles


@pytest.mark.parametrize("kind", ["ntfs3", "exfat", "vfat", "msdos", "fat"])
def test_existing_windows_game_recommends_linux_and_split_survives_remount(
    tmp_path, monkeypatch, qtbot, kind
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    cfg = Config.load(tmp_path / "config.json")
    drive = tmp_path / "ExistingGame"
    drive.mkdir()
    (drive / "SilverPalaceClient.exe").write_bytes(b"exe")
    mount = _mountinfo(tmp_path, [_line(drive, kind, "8:1")])
    monkeypatch.setattr(fstype, "MOUNTINFO", mount)
    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(drive)
    qtbot.waitUntil(lambda: dialog._split_probe is not None)
    assert not dialog.split_box.isHidden()
    assert not dialog.split_note.isHidden()
    assert "recommend a Linux drive" in dialog.split_note.text()
    name = dialog.create_profile()
    assert name
    cfg.save()
    before = cfg.profiles[name][pairedstorage.LAYOUT_KEY]
    mount.write_text(_line(drive, "ext4", "8:1"))
    assert not pairedstorage.is_game_files_only_drive(drive)
    saved = Config.load(tmp_path / "config.json").profiles[name]
    assert saved[pairedstorage.LAYOUT_KEY] == before
    assert pairedstorage.active_layout(saved).install.path == drive


def test_add_rechecks_drive_after_split_offer(tmp_path, monkeypatch, qtbot):
    cfg, drive, dialog = _add_dialog(tmp_path, monkeypatch, qtbot)
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())
    monkeypatch.setattr(fstype, "fs_type", lambda p: "ext4")
    monkeypatch.setattr(fstype, "is_ntfs", lambda p: False)
    name = dialog.create_profile()
    assert name and not pairedstorage.is_paired(cfg.profiles[name])
    assert Path(cfg.profiles[name]["prefix"]).is_relative_to(drive)


def test_store_uses_current_formats_and_lists_linux_first(tmp_path, window, monkeypatch):
    drive = _store_ntfs_library(tmp_path, window, monkeypatch, older_full=True)
    linux = tmp_path / "linux"
    linux.mkdir()
    libraries.add_library(window.config, linux)
    window.config.data[libraries.CONFIG_KEY][-1]["role"] = "game_files"
    monkeypatch.setattr(fstype, "is_ntfs", lambda p: False)
    monkeypatch.setattr(
        fstype, "fs_type", lambda p: "exfat" if Path(p).is_relative_to(drive) else "ext4"
    )
    window.config.save()

    def choose(dialog):
        combo = dialog.library_combo
        assert [combo.itemData(i) for i in range(combo.count())] == ["", str(linux), str(drive)]
        assert not dialog.split_chosen
        combo.setCurrentIndex(2)
        assert dialog.split_chosen
        assert "recommend a Linux drive" in dialog.split_note.text()
        combo.setCurrentIndex(1)
        assert not dialog.split_chosen
        assert not dialog.split_note.text()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QuickInstallDialog, "exec", choose)
    monkeypatch.setattr(window, "_start", lambda *a, **kw: True)
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    window._store_install("direct-silverpalace")
    (profile,) = window.config.profiles.values()
    assert not pairedstorage.is_paired(profile)
    assert Path(profile["prefix"]).is_relative_to(linux)


def test_move_from_linux_has_no_split_and_whole_move_to_windows_is_refused(
    tmp_path, monkeypatch, qtbot
):
    from PyQt6.QtWidgets import QMessageBox

    from nadare.gui.library_picker import SPLIT_PREFIX_LABEL, LibraryPicker

    cfg, page = _settings_game(tmp_path, monkeypatch, qtbot)
    home = tmp_path / "linux_lib" / "Nadare" / "Silver Palace"
    install, prefix = home / "install", home / "prefix"
    install.mkdir(parents=True)
    (install / "SilverPalaceClient.exe").write_bytes(b"exe")
    (prefix / "drive_c").mkdir(parents=True)
    cfg.profiles["silverpalace"].update(
        install_dir=str(install), prefix=str(prefix), owned_dirs=[str(home)],
        owned_trees=["install_dir", "prefix"],
        owned_paths={"install_dir": str(install), "prefix": str(prefix)},
    )
    drive = tmp_path / "ntfs_drive"
    libraries.add_library(cfg, drive, allow_game_files_only=True)
    cfg.save()

    def choose(picker):
        assert SPLIT_PREFIX_LABEL not in [
            picker.list.item(i).text() for i in range(picker.list.count())
        ]
        picker.list.setCurrentRow(1)
        assert picker.chosen() == drive
        return QDialog.DialogCode.Accepted

    warnings = []
    monkeypatch.setattr(type(page), "_choose_library", type(page)._real_choose_library)
    monkeypatch.setattr(LibraryPicker, "exec", choose)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(str(a[2])))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: pytest.fail("no confirmation"))
    # b42 keeps Move as it was: a whole game cannot move onto a Windows drive (#2555).
    assert not page._ask_and_move_home(cfg, "silverpalace", home)
    assert "Windows" in warnings[0]


def test_ntfs_prefix_banner_does_not_suggest_split_for_linux_game(tmp_path, monkeypatch, qtbot):
    prefix = tmp_path / "ntfs_drive" / "prefix"
    view = _page(tmp_path, monkeypatch, qtbot, "direct-silverpalace", prefix)
    view.set_profile("silverpalace", {
        "backend": "direct-silverpalace", "title": "Silver Palace", "prefix": str(prefix),
        "install_dir": str(tmp_path / "linux" / "game"),
    })
    assert not view.ntfs_banner.isHidden()
    assert "Default library" not in view.ntfs_banner_label.text()


def test_quick_install_starts_in_first_linux_library_when_default_is_windows(qtbot):
    dialog = QuickInstallDialog(
        "Game", notice="", describe=lambda path: (path or "/windows", "1 GB free", ""),
        libraries=[("Linux", "/linux"), ("Default library", "")],
    )
    qtbot.addWidget(dialog)
    assert dialog.library_combo.currentData() == dialog.chosen_folder == "/linux"
    assert dialog.folder_text == "/linux"


def test_quick_install_long_library_keeps_recommendation_in_view(qtbot):
    drive = "/media/" + "long-library-name/" * 8
    dialog = QuickInstallDialog(
        "Game", notice="", describe=lambda path: (path or "/linux", "10 GB free", ""),
        libraries=[("Default library", ""), (drive, drive)],
        split_offer=lambda path: "We recommend a Linux drive." if path else "",
    )
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.library_combo.setCurrentIndex(1)
    qtbot.waitUntil(dialog.split_note.isVisible)
    assert dialog.split_note.width() <= dialog._content_scroll.viewport().width()
