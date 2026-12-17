# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2517 step 6: split UI in Add Game, Libraries, Move, Settings, and Game Page."""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core import (
    diskspace,
    fstype,
    libraries,
    pairedstorage,
    paths,
    prefixguard,
)
from nadare.core.config import Config
from nadare.gui.add_game import AddGameDialog
from nadare.gui.game_view import GameView
from nadare.gui.libraries_panel import LibrariesPanel
from nadare.gui.library_picker import SPLIT_PREFIX_LABEL, LibraryPicker
from nadare.gui.settings import SettingsPage


def _mock_ntfs(monkeypatch, folder: Path, *, owner: int | None = None, links: bool = False):
    mine = prefixguard._my_uid()
    uid = mine if owner is None else owner
    monkeypatch.setattr(
        fstype, "fs_type", lambda p: "fuseblk" if Path(p).is_relative_to(folder) else "ext4"
    )
    monkeypatch.setattr(
        fstype, "links_work", lambda p: links if Path(p).is_relative_to(folder) else True
    )
    monkeypatch.setattr(
        prefixguard,
        "_owner_uid",
        lambda p: (uid if p.is_relative_to(folder) else mine) if p.is_dir() else None,
    )


def test_add_game_suitable_drive_keeps_single_folder_layout(tmp_path, monkeypatch, qtbot):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    linux_drive = tmp_path / "linux_drive"
    linux_drive.mkdir()

    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(str(linux_drive))
    assert dialog.split_box.isHidden() is True
    name = dialog.create_profile()
    assert name is not None
    assert pairedstorage.LAYOUT_KEY not in cfg.profiles[name]


def test_add_game_offers_split_for_direct_game_on_ntfs_and_creates_paired_profile(
    tmp_path, monkeypatch, qtbot
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    ntfs_drive.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)

    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(str(ntfs_drive))
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())

    # Split offer appears, showing both paths and free space on each drive.
    assert dialog.split_box.isHidden() is False
    assert "Keep game files here" in dialog.split_checkbox.text()
    assert "Default library" in dialog.split_checkbox.text()
    assert str(ntfs_drive) in dialog.split_install_info.text()
    assert str(paths.profiles_dir()) in dialog.split_prefix_info.text()
    assert "free" in dialog.split_install_info.text()
    assert "free" in dialog.split_prefix_info.text()

    # Unchecked -> refuses (never splits silently).
    assert dialog.split_checkbox.isChecked() is False
    assert dialog.create_profile() is None

    # Checked -> creates a valid paired profile with schema-2 layout and manifests!
    dialog.split_checkbox.setChecked(True)
    name = dialog.create_profile()
    assert name is not None
    profile = cfg.profiles[name]
    layout = pairedstorage.active_layout(profile)
    assert layout is not None
    assert layout.install.path.is_relative_to(ntfs_drive.resolve())
    assert layout.prefix.path == (paths.profiles_dir() / name / "prefix").resolve()
    assert layout.install.owned is True
    assert layout.prefix.owned is True
    assert libraries.library_role(cfg, ntfs_drive) == "game_files"


def test_add_game_when_default_unsuitable_or_small_uses_another_linux_library(
    tmp_path, monkeypatch, qtbot
):
    import threading

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    default = paths.profiles_dir()
    default.mkdir(parents=True)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    ntfs_drive = tmp_path / "ntfs_drive"
    ntfs_drive.mkdir()
    libraries.add_library(cfg, linux_lib)

    _mock_ntfs(monkeypatch, ntfs_drive, links=False)
    monkeypatch.setattr(
        diskspace,
        "free_bytes",
        lambda p: 50 * 1024**2 if Path(p).is_relative_to(default) else 40 * 1024**3,
    )

    # Enumerating configured roots also stats each removable drive (#2517).
    roots = libraries.library_roots
    suggest = pairedstorage.suggest_prefix_library
    probes = []

    def checked_roots(config):
        probes.append(("roots", threading.current_thread()))
        return roots(config)

    def checked_suggestion(config, **kwargs):
        probes.append(("suggest", threading.current_thread()))
        return suggest(config, **kwargs)

    monkeypatch.setattr(libraries, "library_roots", checked_roots)
    monkeypatch.setattr(pairedstorage, "suggest_prefix_library", checked_suggestion)
    dialog = AddGameDialog(cfg, data_root=default, kind="direct-bd2")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(str(ntfs_drive))
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())
    assert dialog.split_box.isHidden() is False
    assert libraries.display_path(linux_lib) in dialog.split_checkbox.text()
    assert {name for name, _ in probes} == {"roots", "suggest"}
    assert all(thread is not threading.main_thread() for _, thread in probes)
    # Long library names must not push the browse button outside the viewport (#2517).
    dialog.show()
    qtbot.waitExposed(dialog)
    qtbot.waitUntil(lambda: dialog._scroll.widget().width() <= dialog._scroll.viewport().width())

    dialog.split_checkbox.setChecked(True)
    name = dialog.create_profile()
    assert name is not None
    layout = pairedstorage.active_layout(cfg.profiles[name])
    assert layout is not None
    assert layout.prefix.path.is_relative_to(linux_lib.resolve())


def test_add_game_never_puts_prefix_on_unsuitable_drive(tmp_path, monkeypatch, qtbot):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    default = paths.profiles_dir()
    default.mkdir(parents=True)
    ntfs_drive = tmp_path / "ntfs_drive"
    ntfs_drive.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)
    # Default is also too small -> no suitable Linux library yet.
    monkeypatch.setattr(
        diskspace,
        "free_bytes",
        lambda p: 10 * 1024**2 if Path(p).is_relative_to(default) else 40 * 1024**3,
    )

    dialog = AddGameDialog(cfg, data_root=default, kind="direct-bd2")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(str(ntfs_drive))
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())
    assert dialog.split_box.isHidden() is False
    dialog.split_checkbox.setChecked(True)
    # Force an unsuitable prefix folder (NTFS) -> MUST refuse!
    dialog.set_split_prefix_library(ntfs_drive)
    assert dialog.create_profile() is None
    assert not cfg.profiles

    # Force a Linux prefix folder that passes link/owner checks but has too little free space ->
    # check_prefix_library MUST still refuse!
    tiny_linux = tmp_path / "tiny_linux"
    tiny_linux.mkdir()
    monkeypatch.setattr(
        diskspace,
        "free_bytes",
        lambda p: 10 * 1024**2 if Path(p).is_relative_to(tiny_linux) else 40 * 1024**3,
    )
    dialog.set_split_prefix_library(tiny_linux)
    assert dialog.create_profile() is None
    assert "Not enough free space" in dialog.error_label.text()
    assert not cfg.profiles


@pytest.mark.parametrize("kind", ["launcher-nikke", "stove-czn"])
def test_add_game_keeps_nikke_and_czn_whole_on_linux_with_explanation(
    tmp_path, monkeypatch, qtbot, kind
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    ntfs_drive.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)

    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind=kind)
    qtbot.addWidget(dialog)
    if kind == "stove-czn":
        dialog.set_prefix(str(ntfs_drive))
    else:
        dialog.set_install_dir(str(ntfs_drive))
    assert dialog.split_box.isHidden() is True
    assert dialog.create_profile() is None
    assert "Wine prefix" in dialog.error_label.text()
    assert "Linux drive" in dialog.error_label.text()


def test_libraries_panel_and_picker_labels_and_split_move_choice(tmp_path, monkeypatch, qtbot):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    linux_drive = tmp_path / "linux_drive"
    ntfs_drive.mkdir()
    linux_drive.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)
    libraries.add_library(cfg, linux_drive)
    libraries.add_library(cfg, ntfs_drive, allow_game_files_only=True)

    panel = LibrariesPanel()
    qtbot.addWidget(panel)
    panel.load(cfg)
    texts = [row.label.text() for row in panel.rows()]
    assert any("Game files only" in t for t in texts)

    # Move picker offers "Keep game files here, move the Wine prefix to a Linux drive".
    picker = LibraryPicker(cfg, "Move game", include_default=False, offer_split_prefix=True)
    qtbot.addWidget(picker)
    labels = [picker.list.item(i).text() for i in range(picker.list.count())]
    assert SPLIT_PREFIX_LABEL in labels

    # Prefix-only picker disables game-files-only libraries.
    pref_picker = LibraryPicker(cfg, "Choose Linux library", include_default=True, prefix_only=True)
    qtbot.addWidget(pref_picker)
    for i in range(pref_picker.list.count()):
        item = pref_picker.list.item(i)
        if item.data(0x0100) == ntfs_drive.resolve():
            assert not bool(item.flags() & item.flags().ItemIsEnabled)


def test_settings_and_game_view_show_both_locations_for_paired_game(tmp_path, monkeypatch, qtbot):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    install_home = ntfs_drive / "Nadare" / "Silver Palace"
    install_dir = install_home / "install"
    install_dir.mkdir(parents=True)
    prefix_home = paths.profiles_dir() / "silverpalace"
    prefix_dir = prefix_home / "prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)

    _mock_ntfs(monkeypatch, ntfs_drive, links=False)
    libraries.add_library(cfg, ntfs_drive, allow_game_files_only=True)
    layout = pairedstorage.build_layout(
        pair_id=pairedstorage.new_pair_id(),
        install_path=install_dir,
        install_folder=install_home,
        install_owned=True,
        prefix_path=prefix_dir,
        prefix_folder=prefix_home,
        prefix_owned=True,
    )
    cfg.add_profile(
        "silverpalace",
        backend="direct-silverpalace",
        title="Silver Palace",
        install_dir=str(install_dir),
        prefix=str(prefix_dir),
        owned_trees=["install_dir", "prefix"],
        owned_paths={
            "install_dir": str(install_dir.resolve()),
            "prefix": str(prefix_dir.resolve()),
        },
        owned_dirs=[str(install_home), str(prefix_home)],
        **{pairedstorage.LAYOUT_KEY: layout},
    )

    # Game page shows both locations for a paired game.
    view = GameView()
    qtbot.addWidget(view)
    view.set_profile("silverpalace", cfg.profiles["silverpalace"])
    assert view.location_label.isHidden() is False
    assert "Game files:" in view.location_label.text()
    assert "Wine prefix:" in view.location_label.text()
    assert libraries.display_path(install_home) in view.location_label.text()
    assert libraries.display_path(prefix_home) in view.location_label.text()

    # Single-folder game keeps location_label hidden.
    cfg.add_profile("plain", backend="direct-bd2", title="Brown Dust 2")
    view.set_profile("plain", cfg.profiles["plain"])
    assert view.location_label.isHidden() is True

    # Settings page shows both locations in place_label.
    page = SettingsPage()
    qtbot.addWidget(page)
    page.load(cfg, "silverpalace")
    assert page.place_label.isHidden() is False
    assert "Game files:" in page.place_label.text()
    assert "Wine prefix:" in page.place_label.text()
    assert str(install_home.resolve()) in page.place_label.text()
    assert str(prefix_home.resolve()) in page.place_label.text()


def test_add_game_split_respects_holds_game_and_records_owned_prefix_on_foreign_reuse(
    tmp_path, monkeypatch, qtbot
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    existing_game = ntfs_drive / "ExistingWindowsGame"
    existing_game.mkdir(parents=True)
    (existing_game / "SilverPalaceClient.exe").write_bytes(b"exe")
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    libraries.add_library(cfg, linux_lib)
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)

    # Case 1: Picking an existing game folder (_holds_game is True) keeps install_dir as picked,
    # unowned, while creating an owned Linux prefix with schema-2 manifest (#2517 A-7).
    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(str(existing_game))
    qtbot.waitUntil(lambda: not dialog.split_box.isHidden())
    dialog.split_checkbox.setChecked(True)
    dialog.set_split_prefix_library(linux_lib)
    name = dialog.create_profile()
    assert name is not None
    prof = cfg.profiles[name]
    layout = pairedstorage.active_layout(prof)
    assert layout is not None
    assert layout.install.path == existing_game
    assert layout.install.owned is False
    assert layout.install.folder is None
    assert layout.prefix.owned is True
    assert layout.prefix.folder is not None
    assert (layout.prefix.folder / libraries.MANIFEST_NAME).is_file()
    # Single owned half omits owned_dirs for downgrade safety (#2517 A-17).
    assert "owned_dirs" not in prof

    # Case 2: Reusing a foreign (unmarked) Nadare/<Game>/install wrapper still records
    # the newly owned prefix and writes its schema-2 manifest (#2517 A-7).
    cfg2 = Config.load(tmp_path / "config2.json")
    linux_lib = tmp_path / "second_linux_lib"
    linux_lib.mkdir()
    ntfs2 = tmp_path / "ntfs2"
    foreign_wrapper = ntfs2 / "Nadare" / "Silver Palace"
    (foreign_wrapper / "install").mkdir(parents=True)
    (foreign_wrapper / "install" / "SilverPalaceClient.exe").write_bytes(b"exe")
    _mock_ntfs(monkeypatch, ntfs2, links=False)
    libraries.add_library(cfg2, linux_lib)
    dialog2 = AddGameDialog(cfg2, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog2)
    dialog2.set_install_dir(str(ntfs2))
    qtbot.waitUntil(lambda: not dialog2.split_box.isHidden())
    dialog2.split_checkbox.setChecked(True)
    dialog2.set_split_prefix_library(linux_lib)
    name2 = dialog2.create_profile()
    assert name2 is not None
    prof2 = cfg2.profiles[name2]
    layout2 = pairedstorage.active_layout(prof2)
    assert layout2 is not None
    assert layout2.install.owned is False
    assert layout2.install.path == foreign_wrapper / "install"
    assert layout2.prefix.owned is True
    assert layout2.prefix.folder is not None
    manifest = libraries.read_manifest(layout2.prefix.folder)
    assert manifest is not None and manifest.pair_id == layout2.pair_id


@pytest.mark.parametrize("partner", ["missing", "matching", "different"])
def test_add_game_readd_paired_ntfs_preserves_pair_id_and_passes_storage_check(
    tmp_path, monkeypatch, qtbot, partner
):
    from nadare.core import storage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    ntfs_drive.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)

    # First add: creates paired profile + schema-2 manifest with pair_id A.
    dialog1 = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog1)
    dialog1.set_install_dir(str(ntfs_drive))
    qtbot.waitUntil(lambda: not dialog1.split_box.isHidden())
    linux_lib = tmp_path / "linux_lib"
    custom_prefix = partner != "missing"
    if custom_prefix:
        linux_lib.mkdir()
        dialog1.set_split_prefix_library(linux_lib)
    dialog1.split_checkbox.setChecked(True)
    name1 = dialog1.create_profile()
    assert name1 is not None
    layout1 = pairedstorage.active_layout(cfg.profiles[name1])
    assert layout1 is not None
    pair_id_a = layout1.pair_id
    layout1.install.path.mkdir(parents=True, exist_ok=True)
    (layout1.install.path / "SilverPalaceClient.exe").write_bytes(b"exe")
    if custom_prefix:
        layout1.prefix.path.mkdir(parents=True)
        (layout1.prefix.path / "save.dat").write_bytes(b"keep")
        if partner == "different":
            libraries.write_paired_manifest(
                cfg.profiles[name1], layout1.prefix, pairedstorage.new_pair_id(),
                maker=libraries.install_id(cfg),
            )
    # Remove profile from Nadare while keeping the NTFS files + schema-2 manifest.
    cfg.remove_profile(name1)
    cfg.save()

    # Re-add on NTFS with split checked: pair_id must match the NTFS manifest so storage is OK!
    dialog2 = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog2)
    dialog2.set_install_dir(str(ntfs_drive))
    qtbot.waitUntil(lambda: not dialog2.split_box.isHidden())
    if custom_prefix:
        dialog2.set_split_prefix_library(linux_lib)
        if partner == "matching":
            assert str(layout1.prefix.path) in dialog2.split_prefix_info.text()
    dialog2.split_checkbox.setChecked(True)
    name2 = dialog2.create_profile()
    assert name2 is not None
    prof2 = cfg.profiles[name2]
    layout2 = pairedstorage.active_layout(prof2)
    assert layout2 is not None
    assert layout2.pair_id == pair_id_a
    if partner == "matching":
        assert layout2.prefix.path == layout1.prefix.path
        assert (layout2.prefix.path / "save.dat").read_bytes() == b"keep"
    elif partner == "different":
        assert layout2.prefix.path != layout1.prefix.path
        assert (layout1.prefix.path / "save.dat").read_bytes() == b"keep"
    assert (
        storage.check_profile_storage(
            prof2, install_dir=layout2.install.path, prefix=layout2.prefix.path
        )
        is None
    )


def test_add_game_split_offer_ignores_root_owned_ext4_and_runs_probes_off_gui_thread(
    tmp_path, monkeypatch, qtbot
):
    import threading

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ext4_mount = tmp_path / "ext4_mount"
    ext4_mount.mkdir()
    # Writable ext4 mount whose top-level mount point is owned by root (uid 0), NOT Nadare/.
    monkeypatch.setattr(fstype, "fs_type", lambda _p: "ext4")
    monkeypatch.setattr(fstype, "links_work", lambda _p: True)
    monkeypatch.setattr(fstype, "write_problem", lambda _p: None)
    monkeypatch.setattr(
        prefixguard,
        "_owner_uid",
        lambda p: 0 if Path(p).resolve() == ext4_mount.resolve() else prefixguard._my_uid(),
    )

    seen_off_main: list[bool] = []
    real_probe = pairedstorage.is_game_files_only_drive

    def spy_probe(path, *, library=False):
        seen_off_main.append(threading.current_thread() is not threading.main_thread())
        return real_probe(path, library=library)

    monkeypatch.setattr(pairedstorage, "is_game_files_only_drive", spy_probe)

    dialog = AddGameDialog(cfg, data_root=paths.profiles_dir(), kind="direct-silverpalace")
    qtbot.addWidget(dialog)
    dialog.set_install_dir(str(ext4_mount))
    qtbot.waitUntil(lambda: dialog._split_probe is not None)
    assert seen_off_main
    assert all(seen_off_main), "split drive probe ran on the GUI thread!"
    assert dialog.split_box.isHidden() is True


def test_libraries_panel_add_folder_accepts_ntfs_and_reunites_cross_library(
    tmp_path, monkeypatch, qtbot
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    linux_drive = tmp_path / "linux_drive"
    ntfs_drive.mkdir()
    linux_drive.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)
    libraries.add_library(cfg, linux_drive)
    cfg.save()

    panel = LibrariesPanel()
    qtbot.addWidget(panel)
    panel.load(cfg)

    scanned_roots: list[object] = []
    monkeypatch.setattr(
        panel,
        "find_games_later",
        lambda roots=None, **kw: scanned_roots.append(roots),
    )
    err = panel.add_folder(str(ntfs_drive))
    assert err == ""
    assert libraries.library_role(cfg, ntfs_drive) == "game_files"
    # Scanning all libraries (roots=None) lets reunite_pairs() match halves across drives!
    assert scanned_roots == [None]

    # A-20: If partner_dir's library was removed while the background scan ran, _offer skips it.
    from nadare.gui.libraries_panel import _look_for_games

    inst_home = ntfs_drive / "Nadare" / "Silver Palace"
    pref_home = linux_drive / "Nadare" / "Silver Palace"
    pair_id = pairedstorage.new_pair_id()
    for home, role in ((inst_home, "install"), (pref_home, "prefix")):
        (home / role).mkdir(parents=True)
        libraries.write_paired_manifest(
            {"backend": "direct-silverpalace", "title": "Silver Palace"},
            pairedstorage.Half(
                role=role, key=pairedstorage.ROLE_TO_KEY[role],
                folder=home, path=home / role, owned=True,
            ),
            pair_id,
        )
    search = _look_for_games(cfg, scanned_roots[0])
    assert len(search.found) == 1 and search.found[0].partner_dir == pref_home
    offered = []
    monkeypatch.setattr(panel, "_choose", lambda items: offered.extend(items))
    panel._offer(search, quiet=True)
    assert len(offered) == 1 and not offered[0][1]
    offered.clear()
    libraries.remove_library(cfg, linux_drive)
    added = panel._offer(search, quiet=True)
    assert added == []
    assert not offered


def test_quick_install_library_choices_hides_game_files_only_libraries(tmp_path, monkeypatch):
    from nadare.gui.main_window import MainWindow

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    linux_drive = tmp_path / "linux_drive"
    ntfs_drive.mkdir()
    linux_drive.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)
    libraries.add_library(cfg, linux_drive)
    libraries.add_library(cfg, ntfs_drive, allow_game_files_only=True)

    dummy = type("_Dummy", (), {"config": cfg})()
    choices = MainWindow._library_choices(dummy)
    folders = [folder for _label, folder in choices]
    assert str(linux_drive.resolve()) in folders
    assert str(ntfs_drive.resolve()) not in folders


def test_settings_change_location_guards_partial_paired_download_and_pops_layout(
    tmp_path, monkeypatch, qtbot
):
    from PyQt6.QtWidgets import QMessageBox

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    install_home = ntfs_drive / "Nadare" / "Silver Palace"
    install_dir = install_home / "install"
    install_dir.mkdir(parents=True)
    (install_dir / "partial.pak").write_bytes(b"partial")
    prefix_home = paths.profiles_dir() / "silverpalace"
    prefix_dir = prefix_home / "prefix"
    layout = pairedstorage.build_layout(
        pair_id=pairedstorage.new_pair_id(),
        install_path=install_dir,
        install_folder=install_home,
        install_owned=True,
        prefix_path=prefix_dir,
        prefix_folder=prefix_home,
        prefix_owned=True,
    )
    cfg.add_profile(
        "silverpalace",
        backend="direct-silverpalace",
        title="Silver Palace",
        install_dir=str(install_dir),
        prefix=str(prefix_dir),
        owned_trees=["install_dir", "prefix"],
        owned_paths={
            "install_dir": str(install_dir.resolve()),
            "prefix": str(prefix_dir.resolve()),
        },
        owned_dirs=[str(install_home), str(prefix_home)],
        **{pairedstorage.LAYOUT_KEY: layout},
    )
    cfg.save()

    page = SettingsPage()
    qtbot.addWidget(page)
    page.load(cfg, "silverpalace")

    # 1. Partial download exists on NTFS -> Change location must delegate to _move_prefix()!
    moved_called: list[bool] = []
    monkeypatch.setattr(page, "_move_prefix", lambda: moved_called.append(True))
    monkeypatch.setattr(page, "_choose_library", lambda _c, _t, _s: None)
    page._change_location()
    assert moved_called == [True]

    # 2. Empty paired profile (no files/subfolders yet) -> Change location switches to a
    #    single-folder Linux library and removes stale storage_layout!
    (install_dir / "partial.pak").unlink()
    install_dir.rmdir()
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    monkeypatch.setattr(page, "_choose_library", lambda _c, _t, _s: str(linux_lib))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    page._change_location()
    assert pairedstorage.LAYOUT_KEY not in cfg.profiles["silverpalace"]
    assert Path(cfg.profiles["silverpalace"]["install_dir"]).is_relative_to(linux_lib.resolve())


@pytest.mark.parametrize("same_device", [True, False])
@pytest.mark.parametrize("mode", ["prefix", "install", "both"])
def test_settings_move_on_already_paired_game_uses_pairedmove_and_keeps_pairing(
    tmp_path, monkeypatch, qtbot, same_device, mode
):
    import threading

    from PyQt6.QtWidgets import QFileDialog, QMessageBox

    from nadare.core import relocate, storage

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    install_home = ntfs_drive / "Nadare" / "Silver Palace"
    install_dir = install_home / "install"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"exe")
    prefix_home = paths.profiles_dir() / "silverpalace"
    prefix_dir = prefix_home / "prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)
    linux_lib2 = tmp_path / "linux_lib2"
    linux_lib2.mkdir()

    layout = pairedstorage.build_layout(
        pair_id=pairedstorage.new_pair_id(),
        install_path=install_dir,
        install_folder=install_home,
        install_owned=True,
        prefix_path=prefix_dir,
        prefix_folder=prefix_home,
        prefix_owned=True,
    )
    cfg.add_profile(
        "silverpalace",
        backend="direct-silverpalace",
        title="Silver Palace",
        install_dir=str(install_dir),
        prefix=str(prefix_dir),
        owned_trees=["install_dir", "prefix"],
        owned_paths={
            "install_dir": str(install_dir.resolve()),
            "prefix": str(prefix_dir.resolve()),
        },
        owned_dirs=[str(install_home), str(prefix_home)],
        **{pairedstorage.LAYOUT_KEY: layout},
    )
    pairedstorage.stamp_present_halves(cfg.profiles["silverpalace"])
    cfg.save()

    probes = []
    tree_bytes = diskspace.tree_bytes

    def checked_size(source):
        probes.append(threading.current_thread())
        return tree_bytes(source)

    monkeypatch.setattr(diskspace, "tree_bytes", checked_size)
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: same_device)
    page = SettingsPage()
    qtbot.addWidget(page)
    page.load(cfg, "silverpalace")
    page._game_idle = True

    confirmed: list[str] = []
    monkeypatch.setattr(page, "_confirm_moved", lambda text: confirmed.append(text))
    games_lib = tmp_path / "games_lib"
    games_lib.mkdir()
    monkeypatch.setattr(page, "_choose_paired_move_mode", lambda _t: mode)
    monkeypatch.setattr(page, "_choose_move_library", lambda *a, **kw: str(games_lib))
    monkeypatch.setattr(page, "_choose_prefix_library", lambda _c, _t, _s: str(linux_lib2))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *a, **k: pytest.fail(f"unexpected warning: {a}"),
    )

    page._move_prefix()
    qtbot.waitUntil(lambda: not page._moving, timeout=5000)
    qtbot.waitUntil(lambda: len(confirmed) == 1, timeout=5000)
    if not same_device:
        assert probes and threading.main_thread() not in probes

    prof = cfg.profiles["silverpalace"]
    assert pairedstorage.is_paired(prof) is True
    new_layout = pairedstorage.active_layout(prof)
    assert new_layout is not None
    assert new_layout.pair_id == layout["pair_id"]
    if mode == "install":
        assert new_layout.prefix.path == prefix_dir
    else:
        assert new_layout.prefix.path.is_relative_to(linux_lib2.resolve())
    if mode == "prefix":
        assert new_layout.install.path == install_dir
    else:
        assert new_layout.install.path.is_relative_to(games_lib.resolve())
    # #2517 Settings must leave the same pair usable after a restart.
    saved = Config.load(cfg.path).profiles["silverpalace"]
    assert pairedstorage.active_layout(saved) == new_layout
    assert storage.check_profile_storage(saved) is None
    assert (
        storage.check_profile_storage(
            prof, install_dir=new_layout.install.path, prefix=new_layout.prefix.path
        )
        is None
    )
    # Movelog was written!
    assert list(paths.logs_dir().rglob("move-*.log"))


@pytest.mark.parametrize("journal_left", [True, False])
def test_settings_split_prefix_move_runs_off_gui_thread_and_reports_accurate_error(
    tmp_path, monkeypatch, qtbot, journal_left
):
    import threading

    from PyQt6.QtWidgets import QFileDialog, QMessageBox, QProgressDialog

    from nadare.core import pairedmove, relocate

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    cfg = Config.load(tmp_path / "config.json")
    old_home = tmp_path / "ntfs" / "Nadare" / "Silver Palace"
    install_dir = old_home / "install"
    prefix_dir = old_home / "prefix"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"exe")
    (prefix_dir / "drive_c").mkdir(parents=True)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    cfg.add_profile(
        "silverpalace",
        backend="direct-silverpalace",
        title="Silver Palace",
        install_dir=str(install_dir),
        prefix=str(prefix_dir),
        owned_trees=["install_dir", "prefix"],
        owned_paths={
            "install_dir": str(install_dir.resolve()),
            "prefix": str(prefix_dir.resolve()),
        },
        owned_dirs=[str(old_home)],
    )
    cfg.save()

    page = SettingsPage()
    qtbot.addWidget(page)
    page.load(cfg, "silverpalace")

    ran_off_main: list[bool] = []
    warnings: list[str] = []
    release = threading.Event()
    cancelled = []

    def failing_execute(c, move, *, cancel=None, progress=None):
        ran_off_main.append(threading.current_thread() is not threading.main_thread())
        if progress is not None:
            progress(50, 100)
        if ran_off_main[-1]:
            release.wait(5)
        cancelled.append(cancel is not None and cancel.cancelled)
        if journal_left:
            c.profiles[move.name][pairedmove.JOURNAL_KEY] = {"phase": "moving", "steps": []}
        else:
            move.steps[0].destination.mkdir(parents=True)
        raise relocate.RelocateError("disk full during move")

    monkeypatch.setattr(pairedmove, "execute", failing_execute)
    monkeypatch.setattr(page, "_choose_prefix_library", lambda _c, _t, _s: str(linux_lib))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _p, _t, text, *a, **k: warnings.append(text) or QMessageBox.StandardButton.Ok,
    )

    page._ask_and_split_prefix(cfg, "silverpalace")
    try:
        dialog = page.findChild(QProgressDialog)
        assert dialog is not None
        qtbot.waitUntil(lambda: dialog.value() == 50 or bool(cancelled), timeout=2000)
        assert dialog.value() == 50
        dialog.canceled.emit()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not page._moving and len(warnings) == 1, timeout=5000)
    assert ran_off_main == [True], "pairedmove.execute ran on the GUI thread!"
    assert cancelled == [True]
    assert "Nothing was changed." not in warnings[0]
    if journal_left:
        assert "recovery" in warnings[0].lower() or "restart" in warnings[0].lower()
    else:
        assert "recovery" not in warnings[0].lower()
        assert "check both locations" in warnings[0].lower()
        log = next(paths.logs_dir().rglob("move-*.log"))
        assert "recovery record kept" not in log.read_text()


def test_settings_move_unmanaged_ntfs_game_offers_split_prefix(tmp_path, monkeypatch, qtbot):
    from PyQt6.QtWidgets import QFileDialog, QMessageBox

    from nadare.core import relocate

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    cfg = Config.load(tmp_path / "config.json")
    ntfs_drive = tmp_path / "ntfs_drive"
    install_dir = ntfs_drive / "ExistingSilverPalace"
    install_dir.mkdir(parents=True)
    (install_dir / "SilverPalaceClient.exe").write_bytes(b"exe")
    prefix_dir = tmp_path / "old_prefix"
    (prefix_dir / "drive_c").mkdir(parents=True)
    linux_lib = tmp_path / "linux_lib"
    linux_lib.mkdir()
    _mock_ntfs(monkeypatch, ntfs_drive, links=False)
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

    confirmed: list[str] = []
    monkeypatch.setattr(page, "_confirm_moved", lambda text: confirmed.append(text))
    monkeypatch.setattr(page, "_choose_prefix_library", lambda _c, _t, _s: str(linux_lib))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *a, **k: pytest.fail(f"unexpected warning: {a}"),
    )

    page._move_prefix()
    qtbot.waitUntil(lambda: not page._moving, timeout=5000)
    qtbot.waitUntil(lambda: len(confirmed) == 1, timeout=5000)
    assert pairedstorage.is_paired(cfg.profiles["silverpalace"]) is True
    assert Path(cfg.profiles["silverpalace"]["prefix"]).is_relative_to(linux_lib.resolve())


def test_gui_removal_dialog_does_not_allow_missing_storage_for_replaced_folder(
    tmp_path, monkeypatch, qtbot
):
    from PyQt6.QtWidgets import QMessageBox, QWidget

    from nadare.core.backends import Status
    from nadare.gui.main_window import MainWindow

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("silverpalace", backend="direct-silverpalace", title="Silver Palace")

    calls: list[bool] = []

    class _FakeWin(QWidget):
        def __init__(self, reason: str) -> None:
            super().__init__()
            self.config = cfg
            self._busy: dict = {}
            self._reason = reason

        def _game_title(self, _p: str) -> str:
            return "Silver Palace"

        def _snapshot(self, _p: str) -> dict:
            return {
                "status": Status(
                    state="error",
                    running=False,
                    message="replaced",
                    data={"storage_missing": True, "storage_reason": self._reason},
                )
            }

        def _remove_game(self, _p, _d, _t, *, allow_missing_storage: bool = False) -> None:
            calls.append(allow_missing_storage)

    monkeypatch.setattr(QMessageBox, "exec", lambda _self: QMessageBox.StandardButton.Yes)

    w1 = _FakeWin("replaced_folder")
    w2 = _FakeWin("missing_folder")
    qtbot.addWidget(w1)
    qtbot.addWidget(w2)
    # replaced_folder MUST NEVER set allow_missing_storage=True!
    MainWindow._on_remove_requested(w1, "silverpalace")
    # missing_folder with no trees chosen sets allow_missing_storage=True!
    MainWindow._on_remove_requested(w2, "silverpalace")
    assert calls == [False, True]
