# SPDX-License-Identifier: GPL-3.0-or-later
"""#2594: files Nadare did not write are not overwritten or deleted."""

from __future__ import annotations

import errno
import hashlib
import io
import os
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core import (
    directdl,
    externalops,
    libraries,
    pairedstorage,
    relocate,
    removal,
    scratch,
    sevenz,
    sophon,
)
from nadare.core import externalpatch as ep
from nadare.core.config import Config


def test_an_adopted_pair_does_not_vouch_for_a_folder_put_there_later(tmp_path):
    install = tmp_path / "lib1" / "Nadare" / "Silver Palace" / "install"
    prefix = tmp_path / "lib2" / "Nadare" / "Silver Palace" / "prefix"
    install.mkdir(parents=True)
    prefix.mkdir(parents=True)
    (install / "SilverPalaceClient.exe").write_bytes(b"exe")
    (prefix / "system.reg").write_bytes(b"reg")
    places = {"install_dir": str(install), "prefix": str(prefix)}
    profile = {
        "backend": "direct-silverpalace", "title": "Silver Palace", **places,
        "owned_trees": list(places), "owned_paths": dict(places),
        "installed_paths": dict(places),
        "owned_dirs": [str(install.parent), str(prefix.parent)],
        pairedstorage.LAYOUT_KEY: pairedstorage.build_layout(
            pair_id=pairedstorage.new_pair_id(),
            install_path=install, install_folder=install.parent, install_owned=True,
            prefix_path=prefix, prefix_folder=prefix.parent, prefix_owned=True,
        ),
    }
    assert pairedstorage.stamp_present_halves(profile)
    old = Config(path=tmp_path / "old.json", data={"profiles": {"silverpalace": profile}})
    maker = libraries.install_id(old)
    assert libraries.record_new_game(profile, "silverpalace", maker=maker)
    config = Config(path=tmp_path / "new.json", data={"profiles": {}, "install_id": maker})
    halves = [
        half
        for root in (install.parents[2], prefix.parents[2])
        for half in libraries.scan(config, root)[0]
    ]
    pairs, notes = libraries.reunite_pairs(halves)
    assert len(pairs) == 1, notes
    name = libraries.adopt(config, pairs[0])
    layout = pairedstorage.active_layout(config.profiles[name])
    assert pairedstorage.verify_half_proof(layout.install)
    assert pairedstorage.verify_half_proof(layout.prefix)

    install.rename(install.with_name("before"))
    install.mkdir()
    (install / "mine.sav").write_bytes(b"mine")
    trees = removal.removable_trees(config, name)
    assert not any(tree.key == "install_dir" and tree.safe for tree in trees)


def _copied(tmp_path: Path) -> tuple[Path, Path]:
    old, new = tmp_path / "old", tmp_path / "new"
    for folder, data in ((old, b"good"), (new, b"\0\0\0\0")):
        folder.mkdir()
        (folder / "save").write_bytes(data)
        os.utime(folder / "save", (1000, 1000))
    return old, new


def test_a_copy_that_lost_its_bytes_keeps_the_original(tmp_path):
    old, new = _copied(tmp_path)
    assert not relocate.remove_original(old, new, recheck=True).removed
    assert (old / "save").read_bytes() == b"good"


def test_a_file_the_game_rewrote_in_the_copy_does_not_keep_the_original(tmp_path):
    old, new = _copied(tmp_path)
    os.utime(new / "save", (5000, 5000))
    assert relocate.remove_original(old, new, recheck=True).removed


def test_the_cache_copy_leaves_a_neighbour_file_and_its_link_alone(tmp_path, monkeypatch):
    cached, target = tmp_path / "cache" / "x", tmp_path / "game" / "data"
    cached.parent.mkdir()
    target.parent.mkdir()
    cached.write_bytes(b"new")
    save = tmp_path / "save"
    save.write_bytes(b"progress")
    link = target.with_name("data.nadare-cache")
    link.symlink_to(save)
    real = os.replace

    def exdev(src, dst, **kwargs):
        if Path(src) == cached:
            raise OSError(errno.EXDEV, "across devices")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", exdev)
    directdl._take_cached_file(cached, target)
    assert target.read_bytes() == b"new"
    assert save.read_bytes() == b"progress"
    assert link.is_symlink()
    assert sorted(p.name for p in target.parent.iterdir()) == ["data", "data.nadare-cache"]


@pytest.mark.parametrize("replaced", [True, False])
def test_undoing_a_translation_keeps_a_file_the_player_replaced(tmp_path, replaced):
    tool = ep.CPDD_EN
    marker, extra = tmp_path / tool.marker, tool.scan_paths[0] + "/extra"
    added = tmp_path / extra
    added.parent.mkdir(parents=True)
    marker.write_bytes(b"translated")
    added.write_bytes(b"added by the patch")
    ep.save_record(tmp_path, ep.make_record(
        tool, tmp_path, tag="t", exe_sha256="a" * 64, changed=[tool.marker, extra],
        created=[extra], game_build=None, marker_sha256=hashlib.sha256(b"stock").hexdigest(),
    ))
    remote = directdl.RemoteFile(
        tool.marker, "http://127.0.0.1:1/x", 5, hashlib.md5(b"stock").hexdigest()
    )
    backend = SimpleNamespace(
        kind=tool.kind, install_dir=lambda: tmp_path, info=lambda *a: None,
        plan=lambda: directdl.Plan("x", "1", files=(remote,)),
        repair_files=lambda paths, plan: marker.write_bytes(b"stock"),
    )
    if replaced:
        added.write_bytes(b"the player's")
    externalops.restore(backend, tool.id)
    assert added.exists() is replaced


def test_an_unfinished_prune_still_knows_which_file_the_player_changed(tmp_path, monkeypatch):
    pkg = sophon.SophonPackage("fixture", "", "", "2", 0)
    ledger = sophon._ledger_path(pkg, tmp_path)
    ledger.parent.mkdir()
    ledger.write_text("changed\nstuck\n")
    os.utime(ledger, (1000, 1000))
    changed, stuck = tmp_path / "changed", tmp_path / "stuck"
    changed.write_bytes(b"mine")
    stuck.touch()
    os.utime(changed, (2000, 2000))
    os.utime(stuck, (1000, 1000))
    (tmp_path / "current").touch()
    entry = sophon.FileEntry("current", 0, hashlib.md5(b"").hexdigest(), ())
    monkeypatch.setattr(sophon, "_load_manifest", lambda *a, **k: [entry])
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):
        if path == stuck:
            raise PermissionError(errno.EACCES, "cannot delete")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse)
        sophon.sync_package(pkg, tmp_path)
    assert changed.exists() and stuck.exists()
    sophon.sync_package(pkg, tmp_path)
    assert not stuck.exists(), "the prune was not retried"
    assert changed.read_bytes() == b"mine"


def _archive_with_a_bad_empty_member() -> bytes:
    """One stored folder holding ``empty`` (0 bytes, a wrong CRC) and ``full`` (1 byte)."""
    packed = b"x"
    crcs = (12345).to_bytes(4, "little") + zlib.crc32(packed).to_bytes(4, "little")
    names = b"\0" + "empty\0full\0".encode("utf-16-le")
    header = (
        b"\x01\x04"
        b"\x06\x00\x01\x09\x01\x00"  # one packed stream of one byte
        b"\x07\x0b\x01\x00\x01\x01\x00\x0c\x01\x00"  # one folder, stored as it is
        b"\x08\x0d\x02\x09\x00\x0a\x01" + crcs + b"\x00\x00"
        b"\x05\x02\x11" + bytes([len(names)]) + names + b"\x00\x00"
    )
    start = (
        len(packed).to_bytes(8, "little")
        + len(header).to_bytes(8, "little")
        + zlib.crc32(header).to_bytes(4, "little")
    )
    return (
        b"7z\xbc\xaf\x27\x1c\x00\x04" + zlib.crc32(start).to_bytes(4, "little") + start
        + packed + header
    )


def test_a_damaged_empty_member_leaves_the_file_already_there(tmp_path):
    (tmp_path / "empty").write_bytes(b"installed")
    with pytest.raises(sevenz.SevenZipError, match="CRC mismatch for empty"):
        sevenz.extract(io.BytesIO(_archive_with_a_bad_empty_member()), tmp_path)
    assert (tmp_path / "empty").read_bytes() == b"installed"


def test_clearing_a_work_folder_stays_out_of_a_drive_mounted_in_it(tmp_path, monkeypatch):
    work, mount = tmp_path / "work", tmp_path / "work" / "drive"
    mount.mkdir(parents=True)
    (mount / "photo").write_bytes(b"x")
    (work / "part").write_bytes(b"x")
    real = os.path.ismount
    monkeypatch.setattr(
        removal.os.path, "ismount", lambda p: Path(os.fspath(p)) == mount or real(p)
    )
    scratch.clear_scratch(work)
    assert (mount / "photo").exists()
    assert not (work / "part").exists()
