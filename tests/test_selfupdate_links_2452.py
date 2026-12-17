# SPDX-License-Identifier: GPL-3.0-or-later
"""Only old version links created by Nadare and no longer needed may go (#2452)."""

import logging
from pathlib import Path

import pytest
from test_selfupdate_old_path import NEW, NEWER, OLD, _download, _file

from nadare.core import selfupdate, shortcuts


@pytest.fixture
def updated(tmp_path, monkeypatch):
    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.delenv("ARGV0", raising=False)
    monkeypatch.setattr(shortcuts, "desktop_dir", lambda: tmp_path / "Desktop")
    monkeypatch.setattr(shortcuts, "applications_dir", lambda: tmp_path / "applications")
    monkeypatch.setattr(
        shortcuts, "find_steam_shortcut_files", lambda: [tmp_path / "shortcuts.vdf"]
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    other = _file(outside, OLD, b"other")
    selfupdate.install_update(_download(outside, b"other update"), other, NEWER)
    first = _file(tmp_path, OLD, b"old")
    second = selfupdate.install_update(_download(tmp_path, b"second"), first, NEW)
    latest = selfupdate.install_update(_download(tmp_path, b"latest"), second, NEWER)
    return first, second, latest


def test_only_recorded_version_links_are_tidied(updated, tmp_path):
    first, second, latest = updated
    custom = tmp_path / OLD.replace("b19", "b18")
    custom.symlink_to(latest.name)
    other = tmp_path / "outside" / OLD
    selfupdate.cleanup_previous(latest)
    assert not first.is_symlink() and not second.is_symlink()
    assert latest.read_bytes() == b"latest"
    assert not (tmp_path / (NEW + ".previous")).exists()
    assert (tmp_path / (OLD + ".previous")).read_bytes() == b"old"
    assert custom.is_symlink() and other.is_symlink()


@pytest.mark.parametrize(
    "kind", ["desktop", "menu", "submenu", "steam", "APPIMAGE", "ARGV0", "running"]
)
def test_a_shortcut_or_active_link_is_kept(updated, tmp_path, kind, monkeypatch):
    first, second, latest = updated
    if kind == "steam":
        (tmp_path / "shortcuts.vdf").write_bytes(shortcuts.vdf_dumps([{"exe": f'"{first}"'}]))
    elif kind in ("desktop", "menu", "submenu"):
        folder = shortcuts.desktop_dir() if kind == "desktop" else shortcuts.applications_dir()
        if kind == "submenu":
            folder = folder / "games"
        folder.mkdir(parents=True)
        (folder / "manual.desktop").write_text(f'[Desktop Entry]\nExec="{first}"\n')
    elif kind != "running":
        monkeypatch.setenv(kind, str(first))
    selfupdate.cleanup_previous(first if kind == "running" else latest)
    assert first.is_symlink() and first.resolve() == latest
    assert not second.is_symlink()


@pytest.mark.parametrize("replacement", ["regular", "elsewhere", "new-link"])
def test_a_replaced_entry_is_never_tidied(updated, replacement):
    first, second, latest = updated
    first.unlink()
    if replacement == "regular":
        first.write_bytes(b"manual")
    else:
        first.symlink_to("elsewhere" if replacement == "elsewhere" else latest.name)
    selfupdate.cleanup_previous(latest)
    assert not second.is_symlink()
    if replacement == "regular":
        assert first.read_bytes() == b"manual"
    else:
        assert first.is_symlink()


def test_link_cleanup_refusal_is_logged_and_retryable(updated, monkeypatch, caplog):
    first, second, latest = updated
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):
        if path in (first, second):
            raise PermissionError("read only")
        return unlink(path, *args, **kwargs)

    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.DEBUG, logger="nadare.core.updatelinks"),
    ):
        patch.setattr(Path, "unlink", refuse)
        selfupdate.cleanup_previous(latest)
    assert first.is_symlink() and second.is_symlink()
    assert "read only" in caplog.text
    selfupdate.cleanup_previous(latest)
    assert not first.is_symlink() and not second.is_symlink()


def test_missing_link_proof_keeps_the_alias(updated):
    from nadare.core import paths

    first, second, latest = updated
    proofs = paths.state_dir() / "selfupdate-link-proofs"
    matches = [
        proof for proof in proofs.glob("*")
        if proof.is_symlink() and proof.readlink() == Path(latest.name)
    ]
    assert len(matches) == 3  # two current aliases and one in another folder
    for proof in matches:
        proof.unlink()
    selfupdate.cleanup_previous(latest)
    assert first.is_symlink() and second.is_symlink()


def test_unavailable_link_proof_keeps_the_alias(tmp_path, monkeypatch):
    import os

    link = os.link

    def refuse_symlink(source, target, **kwargs):
        if not kwargs.get("follow_symlinks", True):
            raise OSError("different filesystems")
        link(source, target, **kwargs)

    monkeypatch.setattr(os, "link", refuse_symlink)
    first = _file(tmp_path, OLD, b"old")
    latest = selfupdate.install_update(_download(tmp_path, b"latest"), first, NEW)
    selfupdate.cleanup_previous(latest)
    assert first.is_symlink() and first.resolve() == latest
