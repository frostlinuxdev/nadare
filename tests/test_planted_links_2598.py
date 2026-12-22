# SPDX-License-Identifier: GPL-3.0-or-later
"""#2598: a link a game planted never makes Nadare write, or run, something outside."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.backends import direct
from nadare.backends.czn.backend_parts import prereqs
from nadare.core import (
    atomicfile,
    directdl,
    gamesandbox,
    prefixfonts,
    sandbox,
    sandboxpaths,
    steamrt,
    userns,
)
from nadare.core import silverpalace_direct as spd
from nadare.core.backends import BackendContext
from nadare.core.config import Config


def test_refuse_links_looks_at_the_folders_below_the_root(tmp_path):
    real = tmp_path / "real"
    (real / "a").mkdir(parents=True)
    root = tmp_path / "root"
    root.symlink_to(real)
    atomicfile.refuse_links(root / "a" / "file", root)  # the root may be a link
    (real / "b").symlink_to(tmp_path)
    with pytest.raises(OSError, match="through a link"):
        atomicfile.refuse_links(root / "b" / "c" / "file", root)


@pytest.fixture
def shim(tmp_path, monkeypatch):
    built = tmp_path / "built.exe"
    built.write_bytes(b"MZfake")
    monkeypatch.setattr(spd, "_usable_prebuilt", lambda: built)
    return tmp_path / "prefix" / "drive_c" / "Games" / ".nadare" / "sp-shim" / spd.SHIM_NAME


def test_the_silver_palace_shim_is_not_written_through_a_link(tmp_path, shim):
    shim.parent.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    shim.with_name(shim.name + ".nadare-tmp").symlink_to(victim)
    shim.symlink_to(victim)
    spd.stage_shim(tmp_path / "prefix", tmp_path / "data")
    assert victim.read_bytes() == b"keep"
    assert shim.read_bytes() == b"MZfake" and not shim.is_symlink()


def test_the_silver_palace_shim_is_not_put_in_a_linked_folder(tmp_path, shim):
    outside = tmp_path / "outside"
    outside.mkdir()
    shim.parent.parent.mkdir(parents=True)
    shim.parent.symlink_to(outside)
    with pytest.raises(spd.HandoffError):
        spd.stage_shim(tmp_path / "prefix", tmp_path / "data")
    assert not list(outside.iterdir())


def test_the_pcsdk_stub_is_not_written_through_a_link(tmp_path):
    source, victim = tmp_path / "stub", tmp_path / "victim"
    source.write_bytes(b"MZ")
    victim.write_bytes(b"keep")
    dest = tmp_path / "game" / "PCSDK.exe"
    dest.parent.mkdir()
    dest.with_name(dest.name + ".part").symlink_to(victim)
    assert prereqs.PrereqsMixin._install_prebuilt_stub(
        dest, source, hashlib.sha256(b"MZ").hexdigest()
    )
    assert victim.read_bytes() == b"keep"
    assert dest.read_bytes() == b"MZ"


def test_the_predownload_record_is_not_written_through_a_link(tmp_path, monkeypatch):
    root, outside = tmp_path / "game", tmp_path / "outside"
    outside.mkdir()
    record = outside / "predownload.json"
    record.write_text("keep")
    config = Config(path=tmp_path / "config.json", data=Config._normalise({"profiles": {"zzz": {
        "backend": "direct-zzz", "prefix": str(tmp_path / "pfx"), "install_dir": str(root),
    }}}))
    backend = direct.ZenlessBackend(
        BackendContext(name="zzz", profile=config.profile("zzz"), config=config)
    )
    exe = backend.direct_target()
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    backend._write_version_file("3.3.0", "zzz")
    state = root / directdl.STATE_DIR
    if state.exists():
        state.rename(tmp_path / "state-before")
    state.symlink_to(outside)
    monkeypatch.setattr(
        direct.ZenlessBackend, "predownload_factory",
        staticmethod(lambda fetch=None, **_: directdl.Plan("zzz", "3.4.0")),
    )
    backend._write_latest("3.3.0")
    backend.check_update()
    assert record.read_text() == "keep"


def test_fonts_are_not_written_into_a_linked_folder(tmp_path, monkeypatch):
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("SourceHanSans.ttc", b"ttc")
    data = packed.getvalue()
    windows, outside = tmp_path / "pfx" / "drive_c" / "windows", tmp_path / "outside"
    windows.mkdir(parents=True)
    outside.mkdir()
    (tmp_path / "pfx" / "user.reg").write_text("WINE REGISTRY Version 2\n")
    (windows / "Fonts").symlink_to(outside)
    with pytest.raises(OSError, match="through a link"):
        prefixfonts.ensure_cjk_fonts(
            tmp_path / "pfx", cache=tmp_path / "cache", busy=lambda _p: False,
            fetch=lambda url, dest, sha256, size: Path(dest).write_bytes(data),
        )
    assert not list(outside.iterdir())


@pytest.mark.parametrize("path", ["/run", "/run/media", "/media"])
def test_a_parent_of_the_drives_is_not_shown_to_a_game(path, tmp_path):
    entry = sandboxpaths.Entry("bind", path)
    assert not sandboxpaths.check(entry, home=str(tmp_path), env={}).ok


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    build = tmp_path / "umu" / "steamrt4"
    copy = build / "pressure-vessel" / "libexec" / "steam-runtime-tools-0" / "srt-bwrap"
    tool = build / "files" / "usr" / "bin" / "steam-runtime-system-info"
    for path in (copy, tool):
        path.parent.mkdir(parents=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(copy)])
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    return build, tool


def _found(monkeypatch, binary):
    monkeypatch.setattr(
        gamesandbox, "locate", lambda *, record: SimpleNamespace(binary=binary)
    )


def test_the_runtime_report_runs_confined(runtime, tmp_path, monkeypatch):
    build, tool = runtime
    _found(monkeypatch, "/usr/bin/bwrap")
    seen: list[str] = []

    def run(argv, **kwargs):
        seen.extend(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True}))

    steamrt.save_report(tmp_path / "logs", run=run)
    assert seen[0] == "/usr/bin/bwrap" and seen[-2:] == [str(tool), "--verbose"]
    assert "--unshare-all" in seen and "--share-net" not in seen and "--bind" not in seen
    assert seen[seen.index(str(build)) - 1] == "--ro-bind"


@pytest.mark.parametrize("flatpak", [False, True])
def test_the_runtime_report_is_skipped_when_it_cannot_be_confined(
    runtime, tmp_path, monkeypatch, flatpak
):
    _found(monkeypatch, None)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: flatpak)
    with pytest.raises(steamrt.Skipped):
        steamrt.save_report(tmp_path / "logs", run=lambda *a, **k: pytest.fail("ran it"))
