# SPDX-License-Identifier: GPL-3.0-or-later
"""Refuse unusable Wine locations before recording, downloading or moving a game."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.backends import azurpromilia, direct, native, wine
from nadare.backends.czn.backend import CznBackend
from nadare.core import fstype, importmove, libraries, prefixguard, relink
from nadare.core.backends import BackendError
from nadare.core.config import Config
from tests._backend_helpers import make_context


def _drive(monkeypatch, folder, *, kind="fuseblk", owner=65534, links=True):
    """The Flatpak can see a foreign uid as nobody even on a writable drive."""
    mine = prefixguard._my_uid()
    monkeypatch.setattr(
        fstype, "fs_type", lambda p: kind if Path(p).is_relative_to(folder) else "ext4"
    )
    monkeypatch.setattr(fstype, "links_work", lambda p: links)
    monkeypatch.setattr(
        prefixguard,
        "_owner_uid",
        lambda p: (owner if p.is_relative_to(folder) else mine) if p.is_dir() else None,
    )


def _deny_write(monkeypatch, folder):
    real = os.access
    monkeypatch.setattr(
        os,
        "access",
        lambda p, mode, **kw: False if p == folder and mode & os.W_OK else real(p, mode, **kw),
    )


def test_library_checks_the_actual_nadare_mount_and_names_both_possibilities(tmp_path, monkeypatch):
    cfg = Config.load(tmp_path / "config.json")
    games = tmp_path / "library" / "Nadare"
    games.mkdir(parents=True)
    _drive(monkeypatch, games)
    with pytest.raises(libraries.LibraryError, match="NTFS or exFAT") as error:
        libraries.add_library(cfg, games.parent)
    assert "another user" in str(error.value)
    assert libraries.library_roots(cfg) == [libraries.default_root()]
    assert not list(games.iterdir())


def test_library_must_be_writable_even_if_links_are_inconclusive(tmp_path, monkeypatch):
    cfg = Config.load(tmp_path / "config.json")
    _drive(monkeypatch, tmp_path, owner=os.getuid(), links=None)
    _deny_write(monkeypatch, tmp_path)
    with pytest.raises(libraries.LibraryError, match="not writable"):
        libraries.add_library(cfg, tmp_path / "Games")
    assert not (tmp_path / "Games").exists()


def test_read_only_mount_wins_over_permissive_access_before_probing(tmp_path, monkeypatch):
    drive = tmp_path / "read-only"
    drive.mkdir()
    cfg = Config.load(tmp_path / "config.json")
    _drive(monkeypatch, drive, owner=os.getuid())
    real = os.statvfs
    monkeypatch.setattr(
        os, "statvfs", lambda p: SimpleNamespace(f_flag=os.ST_RDONLY) if p == drive else real(p)
    )
    monkeypatch.setattr(fstype, "links_work", lambda p: pytest.fail("wrote probe"))
    with pytest.raises(libraries.LibraryError, match="not writable"):
        libraries.add_library(cfg, drive)
    assert not list(drive.iterdir())


def test_inconclusive_link_probe_does_not_promise_a_working_prefix(tmp_path, monkeypatch):
    cfg = Config.load(tmp_path / "config.json")
    drive = tmp_path / "drive"
    drive.mkdir()
    monkeypatch.setattr(fstype, "fs_type", lambda p: "fuse")

    def denied(*args):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(os, "symlink", denied)
    with pytest.raises(libraries.LibraryError, match="writable") as exc:
        libraries.add_library(cfg, drive)
    assert "NTFS" not in str(exc.value) and "no symbolic links" not in str(exc.value)
    assert not list(drive.iterdir())


@pytest.mark.parametrize("kind", ["direct-bd2", "launcher-nikke", "stove-czn"])
def test_add_game_refuses_a_writable_foreign_drive_before_saving(
    tmp_path, monkeypatch, qtbot, kind
):
    from nadare.gui.add_game import AddGameDialog

    cfg = Config.load(tmp_path / "config.json")
    drive = tmp_path / "drive"
    drive.mkdir()
    _drive(monkeypatch, drive)
    dialog = AddGameDialog(cfg, data_root=tmp_path / "data", kind=kind)
    qtbot.addWidget(dialog)
    assert dialog.selected_kind() == kind
    if kind == "stove-czn":
        dialog.set_prefix(str(drive))
    else:
        dialog.set_install_dir(str(drive))
    assert dialog.create_profile() is None
    assert "another user" in dialog.error_label.text()
    assert "Linux drive" in dialog.error_label.text()
    assert not cfg.profiles and not Config.load(cfg.path).profiles
    assert not list(drive.iterdir())


def test_changed_custom_prefix_is_checked_after_expanding_home(monkeypatch):
    pytest.importorskip("PyQt6.QtWidgets")

    from nadare.gui.settings_parts.options import OptionsMixin
    from nadare.gui.settings_parts.persistence import PersistenceMixin

    _drive(monkeypatch, Path.home())
    page = SimpleNamespace(
        _config=None,
        _profile="mine",
        _option_widgets={"wineprefix": SimpleNamespace(text=lambda: "~/Games/prefix")},
        _option_value=OptionsMixin._option_value,
    )
    reason = PersistenceMixin._unsafe_folder_message(page, {"wineprefix": "/previous"})
    assert "another user" in reason and "Linux drive" in reason


@pytest.mark.parametrize("route", ["whole", "import", "prefix"])
def test_move_rejects_a_colonless_target_before_copying(tmp_path, monkeypatch, route):
    cfg = Config.load(tmp_path / "config.json")
    old = tmp_path / "Nadare" / "Game"
    prefix, install = old / "prefix", old / "install"
    (prefix / "drive_c").mkdir(parents=True)
    install.mkdir()
    (install / "game.exe").write_bytes(b"keep")
    cfg.add_profile("game", backend="direct-bd2", prefix=str(prefix), install_dir=str(install))
    profile = cfg.profiles["game"]
    target = tmp_path / "destination"
    target.mkdir()
    _drive(monkeypatch, target, kind="fuse", owner=os.getuid(), links=False)
    with pytest.raises(relink.RelinkError, match="c:") as exc:
        if route == "import":
            importmove.plan(cfg, "game", target)
        elif route == "whole":
            profile.update(owned_dirs=[str(old)], owned_trees=["prefix", "install_dir"])
            relink.check_home_target(profile, target)
        else:
            relink.check_place(target / "prefix")
    assert "NTFS" not in str(exc.value)  # fuse need not be a Windows drive
    assert not list(target.iterdir())
    assert (install / "game.exe").read_bytes() == b"keep"
    assert profile["prefix"] == str(prefix)


@pytest.mark.parametrize("kind", ["fuse", "fuseblk", None])
def test_owner_hint_never_guesses_the_hidden_format(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(fstype, "fs_type", lambda p: kind)
    text = prefixguard.ownership_hint(tmp_path)
    assert "chown" not in text and "remount" not in text
    assert "Move game" in text and "Another folder" in text
    if kind == "fuseblk":
        assert "NTFS or exFAT" in text and "formatted as NTFS" not in text
    else:
        assert "NTFS" not in text and "exFAT" not in text


@pytest.mark.parametrize(
    "backend_type",
    [direct.SilverPalaceBackend, azurpromilia.AzurPromiliaBackend, CznBackend, wine.WineBackend],
)
def test_saved_profile_rechecked_before_setup_or_launch(tmp_path, monkeypatch, backend_type):
    drive = tmp_path / "drive"
    drive.mkdir()
    _drive(monkeypatch, drive)
    backend = backend_type(make_context(tmp_path, backend_type.kind, {"prefix": str(drive / "p")}))
    if backend_type is azurpromilia.AzurPromiliaBackend:
        monkeypatch.setattr(backend, "_require_manifest", lambda: "local")
    monkeypatch.setattr(backend.ctx, "set", lambda *a: pytest.fail("changed profile"))
    if backend_type is wine.WineBackend:
        monkeypatch.setattr(backend, "_run_lock", lambda: pytest.fail("started Wine"))
        action = backend.launch
    else:
        monkeypatch.setattr(
            backend, "_ensure_default_runner", lambda **kw: pytest.fail("runner"), raising=False
        )
        action = backend.install
    with pytest.raises(BackendError, match="another user") as exc:
        action()
    assert "Change location" in str(exc.value)
    assert not list(drive.iterdir())


def test_existing_prefix_is_checked_for_links_before_repair(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    install = tmp_path / "install"
    install.mkdir()
    (install / "file").write_bytes(b"keep")
    _drive(monkeypatch, prefix, owner=os.getuid(), links=False)
    backend = direct.BrownDust2Backend(
        make_context(tmp_path, "direct-bd2", {"prefix": str(prefix), "install_dir": str(install)})
    )
    monkeypatch.setattr(backend, "_sync_direct", lambda: pytest.fail("started repair"))
    with pytest.raises(BackendError, match="c:") as error:
        backend.repair()
    assert "Move game" in str(error.value) and "Another folder" in str(error.value)
    assert (install / "file").read_bytes() == b"keep"


@pytest.mark.parametrize("operation", ["install", "update", "repair", "predownload", "native"])
def test_unwritable_install_stops_before_a_download(tmp_path, monkeypatch, operation):
    install = tmp_path / "install"
    install.mkdir()
    exe = install / "game.exe"
    exe.write_bytes(b"keep")
    _deny_write(monkeypatch, install)
    cls = native.OsuBackend if operation == "native" else direct.WutheringWavesBackend
    backend = cls(make_context(tmp_path, cls.kind, {"install_dir": str(install)}))

    def forbidden(*args, **kwargs):
        pytest.fail("continued to runner setup or download")

    monkeypatch.setattr(backend.ctx, "set", forbidden)
    monkeypatch.setattr(backend, "_sync_direct", forbidden, raising=False)
    monkeypatch.setattr(backend, "direct_target", lambda: exe, raising=False)
    monkeypatch.setattr(backend, "_fetch_appimage", forbidden, raising=False)
    if operation == "predownload":
        monkeypatch.setattr(backend, "_read_version_file", lambda: {"version": "1"})
        monkeypatch.setattr(cls, "predownload_factory", staticmethod(forbidden))
    with pytest.raises(BackendError, match="not writable") as error:
        getattr(backend, "install" if operation == "native" else operation)()
    assert str(install) in str(error.value)
    assert exe.read_bytes() == b"keep"


def test_repair_checks_recorded_empty_install_before_any_prefix_probe(tmp_path, monkeypatch):
    install = tmp_path / "install"
    install.mkdir()
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    folders = {"install_dir": str(install), "prefix": str(prefix)}
    backend = direct.R1999Backend(
        make_context(tmp_path, "direct-r1999", {**folders, "installed_paths": folders})
    )
    monkeypatch.setattr(backend, "_sync_direct", lambda: pytest.fail("started repair"))
    monkeypatch.setattr(fstype, "fs_type", lambda p: "fuse")
    monkeypatch.setattr(fstype, "links_work", lambda p: pytest.fail("wrote probe"))
    with pytest.raises(BackendError, match="Folder missing"):
        backend.repair()
    assert not list(install.iterdir())


@pytest.mark.parametrize("route", ["move", "import", "implicit"])
def test_move_refuses_a_recorded_empty_game_before_a_probe(tmp_path, monkeypatch, route):
    install, prefix = tmp_path / "install", tmp_path / "prefix"
    install.mkdir()
    (prefix / "drive_c").mkdir(parents=True)
    folders = {"install_dir": str(install), "prefix": str(prefix)}
    ctx = make_context(tmp_path, "direct-bd2", {**folders, "installed_paths": folders})
    if route == "implicit":
        del ctx.profile["install_dir"]  # the record is all we have, as in removal._storage_problem
    monkeypatch.setattr(fstype, "fs_type", lambda p: "fuse")
    monkeypatch.setattr(fstype, "links_work", lambda p: pytest.fail("wrote probe"))
    with pytest.raises(relink.RelinkError, match="Folder missing"):
        if route == "import":
            importmove.plan(ctx.config, ctx.name, tmp_path / "new")
        else:
            relink.check_movable(ctx.profile)
    assert (prefix / "drive_c").is_dir()
    assert not list(install.iterdir())
