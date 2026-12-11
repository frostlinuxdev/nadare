# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace installs straight from the publisher's CDN (``direct-silverpalace``, #1979).

The file list comes from Nadare's index (the Stella Sora model); the game starts without the
publisher's launcher. Nadare also writes the game's own version file, so the publisher's
launcher would recognise the install, and reads that file to adopt an install the launcher made.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import direct
from nadare.core import backends, directdl, profilenames
from nadare.core import directkinds as dk
from nadare.core.backends import BackendError
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"
BASES = ["https://sppkgprod.silverpalacegame.com/", "https://sppkgob.elementagames.com/"]


def _doc(**over):
    doc = {
        "schema": 1,
        "game_tag": "silverpalace",
        "version": "1.0.0.0",
        "base_urls": list(BASES),
        "files": [
            {
                "path": "SilverPalaceClient.exe",
                "size": 3,
                "md5": hashlib.md5(b"exe").hexdigest(),
                "url": "cli/app/x/aa/base/SilverPalaceClient.exe",
            }
        ],
    }
    doc.update(over)
    return doc


def _publish(folder: Path, doc) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(doc).encode()
    (folder / "silverpalace.json").write_bytes(raw)
    index = {
        "silverpalace": {
            "version": doc["version"],
            "url": "silverpalace.json",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    }
    (folder / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return folder / "index.json"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)
    monkeypatch.delenv("NADARE_SILVERPALACE", raising=False)


@pytest.fixture
def backend(tmp_path):
    values = {"prefix": str(tmp_path / "prefix"), "install_dir": str(tmp_path / "game")}
    return backends.get(KIND)(make_context(tmp_path, KIND, values))


# ---------------------------------------------------------------- the list's launch arguments
def test_a_list_without_launch_arguments_has_none(tmp_path):
    manifest = sp.load_manifest(str(_publish(tmp_path, _doc())))
    assert manifest.launch_args == ()


def test_the_servers_launch_arguments_are_kept_in_order(tmp_path):
    doc = _doc(launch_args=["-Foo=1", "-bar"])
    manifest = sp.load_manifest(str(_publish(tmp_path, doc)))
    assert manifest.launch_args == ("-Foo=1", "-bar")
    assert sp.to_plan(manifest).extra["launch_args"] == ("-Foo=1", "-bar")


@pytest.mark.parametrize(
    "value",
    ["-a -b", [1], ["ok", ""], ["a\0b"], ["x" * 1025], ["-a"] * 65],
)
def test_bad_launch_arguments_are_refused(tmp_path, value):
    with pytest.raises(sp.ManifestError, match="launch_args"):
        sp.load_manifest(str(_publish(tmp_path, _doc(launch_args=value))))


# ---------------------------------------------------------------- the plan
def test_the_plan_removes_files_a_newer_list_drops(tmp_path):
    plan = sp.to_plan(sp.load_manifest(str(_publish(tmp_path, _doc()))))
    assert plan.prune_files is True
    assert plan.exe == "SilverPalaceClient.exe"


def test_resolve_reads_the_named_index(tmp_path):
    index = _publish(tmp_path / "idx", _doc(version="1.0.1.0"))
    plan = sp.resolve(None, manifest_index=str(index))
    assert plan.version == "1.0.1.0" and plan.game_tag == "silverpalace"


def test_no_list_is_a_download_error_the_page_can_show():
    with pytest.raises(directdl.DirectError, match="no file list"):
        sp.resolve(None, manifest_index="")
    assert issubclass(sp.ManifestError, directdl.DirectError)


# ---------------------------------------------------------------- the game's version file
def test_the_version_file_is_a_json_line_and_its_sha256():
    text = sp.game_conf_text("1.0.0.0", "C:\\Games\\SilverPalace", "2026-12-11")
    line, digest = text.split("\n")
    assert hashlib.sha256(line.encode()).hexdigest() == digest
    assert not text.endswith("\n")
    assert json.loads(line) == [
        {"pakRV": ""},
        {"gamePackageEnv": "Release"},
        {"GameInstallTime": "2026-12-11"},
        {"gamePackageVersion": "1.0.0.0"},
        {"GameStartTime": ""},
        {"gamePackageRegion": "glb_release"},
        {"gamePackagePlatform": "official"},
        {"mainPackageRV": ""},
        {"SilverPalacerPath": "C:\\Games\\SilverPalace"},
    ]
    # The launcher's own spelling: no spaces after separators.
    assert line.startswith('[{"pakRV":""},{"gamePackageEnv":"Release"}')


def _write_conf(folder: Path, text: str) -> Path:
    path = folder / "SDKGamedata" / "Version" / "game.conf.dat"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def test_the_version_is_read_from_the_launchers_file(tmp_path):
    _write_conf(tmp_path, sp.game_conf_text("1.0.2.0", "N:\\x", "2026-12-11"))
    assert sp.read_game_version(tmp_path) == "1.0.2.0"


def test_a_changed_version_file_is_not_trusted(tmp_path):
    text = sp.game_conf_text("1.0.2.0", "N:\\x", "2026-12-11").replace("1.0.2.0", "9.9.9.9", 1)
    _write_conf(tmp_path, text)
    assert sp.read_game_version(tmp_path) is None


def test_no_link_and_no_huge_file_is_read(tmp_path):
    assert sp.read_game_version(tmp_path) is None
    assert sp.read_game_version(None) is None
    real = tmp_path / "real.dat"
    real.write_text(sp.game_conf_text("1.0.0.0", "C:\\x", "2026-12-11"), encoding="utf-8")
    link = tmp_path / "g" / "SDKGamedata" / "Version" / "game.conf.dat"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    assert sp.read_game_version(tmp_path / "g") is None
    _write_conf(tmp_path / "h", "x" * (70 * 1024))
    assert sp.read_game_version(tmp_path / "h") is None


def test_windows_paths_for_the_version_file(tmp_path):
    prefix = tmp_path / "prefix"
    inside = prefix / "drive_c" / "Games" / "Silver Palace"
    assert sp.windows_path(prefix, inside) == "C:\\Games\\Silver Palace"
    assert sp.windows_path(prefix, Path("/data/games/sp")) == "Z:\\data\\games\\sp"


# ---------------------------------------------------------------- the kind
def test_the_direct_kind_replaces_the_launcher_kind():
    cls = backends.get(KIND)
    assert issubclass(cls, direct.DirectBackend)
    assert cls.display_name == "Silver Palace" and cls.game_tag == "silverpalace"
    assert KIND in dk.DIRECT_KINDS and KIND in dk.ART
    assert dk.SILVERPALACE_KINDS == frozenset({KIND})
    assert profilenames.short_name(KIND) == "silverpalace"
    assert "launcher-silverpalace" not in dk.LAUNCHER_KINDS
    assert dk.RETIRED_KINDS["launcher-silverpalace"] == ("Silver Palace", KIND)


def test_the_kind_is_offered_unless_switched_off(monkeypatch):
    # Silver Palace is announced (#1979): the Store offers it; NADARE_SILVERPALACE=0 hides it.
    monkeypatch.delenv("NADARE_SILVERPALACE", raising=False)
    assert KIND not in dk.gated_off_kinds()
    monkeypatch.setenv("NADARE_SILVERPALACE", "1")
    assert KIND not in dk.gated_off_kinds()
    monkeypatch.setenv("NADARE_SILVERPALACE", "0")
    assert KIND in dk.gated_off_kinds()


def test_play_and_stop_follow_the_game_process(backend):
    cls = type(backend)
    assert cls.direct_exe == "SilverPalaceClient.exe"
    assert "SilverPalaceClient-Win64-Shipping.exe" in cls.launcher_names
    assert "SilverPalaceClient.exe" in cls.launcher_names


def test_the_list_source_comes_from_the_profile(tmp_path):
    values = {"prefix": str(tmp_path / "p"), "manifest_index": "/srv/sp/index.json"}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    assert b.plan_kwargs() == {"manifest_index": "/srv/sp/index.json"}
    assert any(o.key == "manifest_index" for o in type(b).options)


def test_no_list_refuses_install_with_a_message(backend, monkeypatch):
    monkeypatch.setenv("SILVERPALACE_MANIFEST_INDEX", str(Path("/nonexistent/index.json")))
    with pytest.raises(BackendError, match="Silver Palace"):
        backend.plan()


def test_a_sync_writes_the_games_version_file_and_keeps_the_launch_arguments(backend, tmp_path):
    index = _publish(tmp_path / "idx", _doc(launch_args=["-Foo=1"]))
    plan = sp.resolve(None, manifest_index=str(index))
    backend.install_dir().mkdir(parents=True)
    backend._record_synced_version(plan)
    conf = backend.install_dir() / "SDKGamedata" / "Version" / "game.conf.dat"
    line, _digest = conf.read_text(encoding="utf-8").split("\n")
    fields = {k: v for item in json.loads(line) for k, v in item.items()}
    assert fields["gamePackageVersion"] == "1.0.0.0"
    assert fields["SilverPalacerPath"] == sp.windows_path(backend.prefix(), backend.install_dir())
    assert backend.launch_extra_args() == ["-Foo=1"]


def test_an_update_keeps_the_first_install_date(backend, tmp_path):
    backend.install_dir().mkdir(parents=True)
    _write_conf(backend.install_dir(), sp.game_conf_text("1.0.0.0", "N:\\x", "2026-01-02"))
    plan = sp.resolve(None, manifest_index=str(_publish(tmp_path / "idx", _doc(version="1.0.1.0"))))
    backend._record_synced_version(plan)
    conf = backend.install_dir() / "SDKGamedata" / "Version" / "game.conf.dat"
    fields = {k: v for item in json.loads(conf.read_text().split("\n")[0]) for k, v in item.items()}
    assert fields["GameInstallTime"] == "2026-01-02"
    assert fields["gamePackageVersion"] == "1.0.1.0"


def test_no_launch_arguments_before_a_sync(backend):
    assert backend.launch_extra_args() == []


def test_an_install_the_launcher_made_shows_its_version(backend):
    backend.install_dir().mkdir(parents=True)
    _write_conf(backend.install_dir(), sp.game_conf_text("1.0.0.0", "N:\\x", "2026-12-11"))
    record = backend._read_version_file()
    assert record is not None and record["version"] == "1.0.0.0" and record["imported"]


def test_a_read_only_game_folder_does_not_fail_the_sync(backend, tmp_path):
    plan = sp.resolve(None, manifest_index=str(_publish(tmp_path / "idx", _doc())))
    backend.install_dir().mkdir(parents=True)
    os.chmod(backend.install_dir(), 0o500)
    try:
        backend._record_synced_version(plan)  # no exception
    finally:
        os.chmod(backend.install_dir(), 0o700)


def test_the_sandbox_is_off_by_default():
    # Silver Palace runs on the umu path with the Sandbox off, like its launcher did (#2077).
    from nadare.core import backends

    assert backends.sandbox_default("direct-silverpalace") is False
