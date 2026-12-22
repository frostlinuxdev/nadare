# SPDX-License-Identifier: GPL-3.0-or-later
"""#2580: NTE can be updated by Perfect World's launcher instead of Nadare.

With ``nte_updates: launcher`` Nadare offers no update of its own (so nothing blocks Play
and no automatic update starts), refuses Update with a pointer to the launcher, and records
the version the launcher updated the game to. With the default nothing changes.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from _backend_helpers import make_context

from nadare.backends import nte_voices
from nadare.backends.direct import NteDirectBackend
from nadare.core.backends import BackendError
from nadare.core.sources import nte

PATCHER = "NTEGlobal/UserData/Patcher/PatcherSDK/config.xml"


@pytest.fixture(autouse=True)
def _own_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def _backend(tmp_path, updates: str | None, *, version="1.5.12", latest="1.5.12"):
    values = {"install_dir": str(tmp_path / "nte"), "prefix": str(tmp_path / "prefix")}
    if updates is not None:
        values["nte_updates"] = updates
    backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
    game = backend.install_dir() / nte.EXE
    game.parent.mkdir(parents=True, exist_ok=True)
    game.write_bytes(b"MZ")
    backend._write_version_file(version, "nte")
    path = backend._version_path()
    data = json.loads(path.read_text())
    data["nte_voice_packs"] = "en+ja"
    if version.startswith("1.6"):
        data[nte_voices.FULL_GAME_KEY] = True
    path.write_text(json.dumps(data))
    backend._write_latest(latest)
    return backend


def _patcher(backend, version: str | None, body: str | None = None) -> None:
    path = backend.install_dir() / PATCHER
    path.parent.mkdir(parents=True, exist_ok=True)
    if body is None:
        body = (
            '<?xml version="1.0" encoding="utf-8" ?>\n<config>\n'
            "    <LocalBranch>PC_160</LocalBranch>\n"
            f"    <ResVersion>{version}</ResVersion>\n</config>\n"
        )
    path.write_text(body, encoding="utf-8")


def _no_launcher(backend, monkeypatch):
    monkeypatch.setattr(backend, "_launcher_running", lambda: False)
    monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)


def test_the_option_defaults_to_nadare():
    option = next(o for o in NteDirectBackend.options if o.key == "nte_updates")
    assert option.default == "nadare"
    assert {value for _label, value in option.choices} == {"nadare", "launcher"}


@pytest.mark.parametrize("updates", [None, "nadare", "bogus"])
def test_nadare_mode_still_offers_the_update(tmp_path, updates):
    status = _backend(tmp_path, updates, latest="1.6.2").status()
    assert status.data["update_available"] is True


def test_launcher_mode_offers_no_update(tmp_path):
    status = _backend(tmp_path, "launcher", latest="1.6.2").status()
    assert not status.data.get("update_available")
    assert status.data["updates_by_launcher"] is True


def test_launcher_mode_offers_no_missing_files_or_voice_packs(tmp_path):
    backend = _backend(tmp_path, "launcher", version="1.6.2", latest="1.6.2")
    path = backend._version_path()
    data = json.loads(path.read_text())
    del data[nte_voices.FULL_GAME_KEY]
    del data["nte_voice_packs"]
    path.write_text(json.dumps(data))
    status = backend.status()
    assert not status.data.get("update_available")
    assert status.data.get("latest_version") in (None, "1.6.2")


def test_launcher_mode_refuses_update_and_points_to_the_launcher(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "launcher", latest="1.6.2")
    monkeypatch.setattr(backend, "_sync_direct", lambda: pytest.fail("Nadare synced"))
    with pytest.raises(BackendError, match="launcher"):
        backend.update()


def test_launcher_mode_never_blocks_play(tmp_path, monkeypatch):
    from nadare import launchnotice

    backend = _backend(tmp_path, "launcher", latest="1.6.2")
    monkeypatch.setattr(backend, "check_update", lambda *a, **k: None)
    assert launchnotice._direct_update_needed(backend, "nte") is None


def test_launcher_mode_records_the_launchers_version(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "launcher", latest="1.5.12")
    _no_launcher(backend, monkeypatch)
    _patcher(backend, "1.6.2")
    status = backend.status()
    assert backend._read_version_file()["version"] == "1.6.2"
    assert status.version == "1.6.2"
    assert backend._read_latest()["version"] == "1.6.2"


def test_nothing_is_recorded_while_the_launcher_runs(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "launcher")
    monkeypatch.setattr(backend, "_launcher_running", lambda: True)
    monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)
    _patcher(backend, "1.6.2")
    backend.status()
    assert backend._read_version_file()["version"] == "1.5.12"


@pytest.mark.parametrize(
    ("version", "body"),
    [("1.5.12", None), ("1.4.11", None), ("", None), ("x.y", None), (None, "<config><")],
)
def test_an_older_same_or_unreadable_launcher_record_is_ignored(
    tmp_path, monkeypatch, version, body
):
    backend = _backend(tmp_path, "launcher")
    _no_launcher(backend, monkeypatch)
    _patcher(backend, version, body)
    backend.status()
    assert backend._read_version_file()["version"] == "1.5.12"


def test_nadare_mode_does_not_follow_the_launcher(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "nadare")
    _no_launcher(backend, monkeypatch)
    _patcher(backend, "1.6.2")
    backend.status()
    assert backend._read_version_file()["version"] == "1.5.12"
