# SPDX-License-Identifier: GPL-3.0-or-later
"""A Wine prefix owned by another user is named as such, not as "exit 1" (#2328).

Wine refuses a prefix that belongs to another user ("… is not owned by you"). That happens when a
drive comes back from a system update or a remount with another owner. Nadare stops before running
anything in such a prefix and says whose it is and how to take it back; a failed run whose output
shows Wine's refusal says the same.
"""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from nadare.backends import azurpromilia, wine
from nadare.backends.czn import backend as czn_backend
from nadare.core import prefixguard, runtimewatch
from nadare.core.backends import BackendError
from tests._backend_helpers import make_context


@pytest.fixture
def someone_else(monkeypatch):
    """Every existing folder now looks owned by another user."""
    monkeypatch.setattr(prefixguard, "_my_uid", lambda: 4242)


def test_an_owned_prefix_is_fine(tmp_path):
    (tmp_path / "pfx").mkdir()
    assert prefixguard.foreign_owner(tmp_path) is None
    prefixguard.require_owned(tmp_path)  # no error


def test_a_missing_prefix_is_left_to_the_code_that_creates_it(tmp_path, someone_else):
    assert prefixguard.foreign_owner(tmp_path / "not-yet") is None


def test_a_prefix_of_another_user_is_refused_with_the_fix(tmp_path, someone_else, monkeypatch):
    monkeypatch.setattr(prefixguard.fstype, "fs_type", lambda path: "ext4")
    with pytest.raises(BackendError) as info:
        prefixguard.require_owned(tmp_path)
    text = str(info.value)
    assert str(tmp_path) in text
    assert "another user" in text
    assert "sudo chown -R" in text
    assert "Move game" in text and "Another folder" in text
    assert "remount" not in text


def test_protons_pfx_inside_an_owned_folder_is_checked_too(tmp_path, monkeypatch):
    pfx = tmp_path / "pfx"
    pfx.mkdir()
    mine = prefixguard._my_uid()
    monkeypatch.setattr(
        prefixguard, "_owner_uid", lambda path: mine if Path(path) == tmp_path else mine + 1
    )
    with pytest.raises(BackendError) as info:
        prefixguard.require_owned(tmp_path)
    assert str(pfx) in str(info.value)


@pytest.fixture
def no_runner_setup(monkeypatch):
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)


def test_a_wine_game_refuses_before_building_the_command(tmp_path, someone_else, no_runner_setup):
    backend = azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))
    backend.prefix().mkdir(parents=True)
    with pytest.raises(BackendError, match="another user"):
        backend._prefix_command(["tool.exe"])


def test_the_wine_backend_refuses_too(tmp_path, someone_else):
    prefix = tmp_path / "pfx"
    prefix.mkdir()
    backend = wine.WineBackend(
        make_context(tmp_path, "wine", {"exe": str(tmp_path / "g.exe"), "prefix": str(prefix)})
    )
    with pytest.raises(BackendError, match="another user"):
        backend._prefix_command(["g.exe"])


def test_czn_refuses_too(tmp_path, someone_else):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    backend = czn_backend.CznBackend(make_context(tmp_path, "czn", {"prefix": str(prefix)}))
    with pytest.raises(BackendError, match="another user"):
        backend._prefix_command(["game.exe"])


@pytest.mark.parametrize(
    "line",
    [
        "wineserver: /mnt/games/X/prefix/pfx is not owned by you",
        "wine: '/mnt/games/X/prefix/pfx' is not owned by you",
    ],
)
def test_wines_refusal_in_the_output_is_explained(line):
    watch = runtimewatch.RuntimeWatch()
    watch.feed("some other line")
    watch.feed(line)
    text = watch.explain("prefix creation failed (exit 1)")
    assert text.startswith("prefix creation failed (exit 1)")
    assert "/mnt/games/X/prefix/pfx" in text
    assert "another user" in text and "Move game" in text


def test_ordinary_output_adds_no_ownership_hint():
    watch = runtimewatch.RuntimeWatch()
    watch.feed("wine: created the configuration directory '/x/pfx'")
    assert watch.explain("failed") == "failed"


def test_make_prefix_again_refuses_before_moving_anything(tmp_path, someone_else, monkeypatch):
    backend = azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))
    backend.prefix().mkdir(parents=True)
    monkeypatch.setattr(type(backend), "_running_elsewhere", lambda self: False)
    from nadare.core import prefixmove

    moved = []
    monkeypatch.setattr(prefixmove, "begin_rebuild", lambda *a, **k: moved.append(a))
    with pytest.raises(BackendError, match="another user"):
        backend.remake_prefix()
    assert moved == []
    assert backend.prefix().is_dir()


def test_czn_make_prefix_again_refuses_before_moving_anything(tmp_path, someone_else, monkeypatch):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    backend = czn_backend.CznBackend(make_context(tmp_path, "czn", {"prefix": str(prefix)}))
    monkeypatch.setattr(type(backend), "_running", lambda self: False)
    from nadare.core import prefixmove

    moved = []
    monkeypatch.setattr(prefixmove, "begin_rebuild", lambda *a, **k: moved.append(a))
    with pytest.raises(BackendError, match="another user"):
        backend.remake_prefix()
    assert moved == []


@pytest.mark.parametrize(
    ("kind", "name"),
    [("ntfs3", "NTFS"), ("ntfs", "NTFS"), ("fuseblk", "NTFS"), ("exfat", "exFAT"), ("vfat", "FAT")],
)
def test_a_windows_format_drive_gets_the_mount_fix_not_chown(tmp_path, monkeypatch, kind, name):
    """On NTFS/exFAT/FAT the mount sets every file's owner, so chown cannot take it back."""
    monkeypatch.setattr(prefixguard.fstype, "fs_type", lambda path: kind)
    text = prefixguard.ownership_hint(tmp_path)
    assert str(tmp_path) in text
    assert "another user" in text
    assert name in text
    assert "sudo chown" not in text
    assert "uid=" not in text and "fstab" not in text  # no mount settings for players to edit
    assert "Move game" in text and "folder on a Linux drive" in text  # the game moves whole
    assert "keep the Wine prefix" not in text


@pytest.mark.parametrize("kind", ["ext4", "btrfs", "xfs"])
def test_a_linux_drive_still_gets_chown(tmp_path, monkeypatch, kind):
    """On a Linux file system the owner is stored per file, so chown really fixes it."""
    monkeypatch.setattr(prefixguard.fstype, "fs_type", lambda path: kind)
    text = prefixguard.ownership_hint(tmp_path)
    assert "another user" in text and "NTFS" not in text
    assert f"sudo chown -R \"$(id -u):$(id -g)\" {shlex.quote(str(tmp_path))}" in text
    assert "Move game" in text
    assert "remount" not in text


@pytest.mark.parametrize("kind", ["ntfs3", "fuseblk", "exfat", "vfat"])
def test_a_windows_format_drive_never_gets_chown(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(prefixguard.fstype, "fs_type", lambda path: kind)
    text = prefixguard.ownership_hint(tmp_path)
    assert "sudo" not in text and "chown" not in text
    assert "Move game" in text


@pytest.mark.parametrize("kind", [None, "fuse"])
def test_an_unknown_drive_gets_only_the_move_advice(tmp_path, monkeypatch, kind):
    """The file-chooser portal shows as plain fuse and hides the real drive: no guess."""
    monkeypatch.setattr(prefixguard.fstype, "fs_type", lambda path: kind)
    text = prefixguard.ownership_hint(tmp_path)
    assert "sudo" not in text and "NTFS" not in text
    assert "Move game" in text
