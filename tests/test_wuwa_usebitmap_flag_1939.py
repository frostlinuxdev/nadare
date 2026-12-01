# SPDX-License-Identifier: GPL-3.0-or-later
"""#1939: Nadare writes WuWa's ``usebitmap.flag`` itself before each launch.

3.8 and later show their sign-in and captcha web pages white unless the empty file
``Client/Binaries/Win64/ThirdParty/KrPcSdk_Global/KRSDKRes/KRSDKWebViewOSR/usebitmap.flag``
is in the game folder. Only the runner's ``umu-3513350`` fix made it; inside the Flatpak
Proton runs without umu, so the fix never ran there.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends import direct
from nadare.core import directdl as dd
from nadare.core import installedfiles

THIRDPARTY = Path("Client/Binaries/Win64/ThirdParty/KrPcSdk_Global")
FLAG = THIRDPARTY / "KRSDKRes/KRSDKWebViewOSR/usebitmap.flag"


def _backend(tmp_path: Path) -> direct.WutheringWavesBackend:
    values = {"install_dir": str(tmp_path / "wuwa"), "prefix": str(tmp_path / "prefix")}
    return direct.WutheringWavesBackend(make_context(tmp_path, "direct-wuwa", values))


def _game_folder(backend: direct.WutheringWavesBackend, folder: bool = True) -> Path:
    """A game folder with the game binary, and the SDK folder when ``folder``."""
    root = backend.install_dir()
    exe = root / backend.GAME_EXE
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    if folder:
        (root / THIRDPARTY).mkdir(parents=True, exist_ok=True)
    return root


def _launch(backend: direct.WutheringWavesBackend, monkeypatch) -> list[str]:
    """``launch()`` with the runner and the prefix work stubbed out; the calls it made."""
    calls: list[str] = []
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda strict: None)
    monkeypatch.setattr(backend, "_ensure_game_drive", lambda: None)
    monkeypatch.setattr(backend, "_launch_direct", lambda: calls.append("launch") or 0)
    assert backend.launch() == 0
    return calls


def test_the_launch_writes_the_empty_bitmap_flag(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    root = _game_folder(backend)
    flag = root / FLAG
    assert not flag.exists()

    calls = _launch(backend, monkeypatch)

    assert calls == ["launch"]
    assert flag.is_file()
    assert flag.read_bytes() == b""


def test_an_existing_flag_is_not_touched(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    root = _game_folder(backend)
    flag = root / FLAG
    flag.parent.mkdir(parents=True)
    flag.write_bytes(b"the player's own file")

    _launch(backend, monkeypatch)

    assert flag.read_bytes() == b"the player's own file"


def test_no_sdk_folder_creates_nothing(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    root = _game_folder(backend, folder=False)
    assert not (root / THIRDPARTY).exists()

    _launch(backend, monkeypatch)

    assert not (root / "Client" / "Binaries" / "Win64" / "ThirdParty").exists()


def test_a_folder_that_refuses_the_file_does_not_stop_the_launch(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    root = _game_folder(backend)
    refused = root / FLAG.parent
    real_mkdir = Path.mkdir

    def mkdir(self, *args, **kwargs):
        # A mode bit would not stop root, which is who CI runs as: refuse the write itself.
        if self == refused:
            raise PermissionError(13, "Permission denied", str(self))
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    calls = _launch(backend, monkeypatch)
    assert calls == ["launch"]
    assert not (root / FLAG).exists()


@pytest.fixture
def synced(tmp_path, monkeypatch):
    """A WuWa backend installed from a local server (two files, plus the SDK folder)."""
    exe = b"MZ"
    sdk = b"KR SDK"
    srv = Server({"/exe.bin": exe, "/sdk.bin": sdk})

    def plan(fetch=None, **_kwargs) -> dd.Plan:
        return dd.Plan(
            "wuwa",
            "3.8.0",
            files=(
                dd.RemoteFile(
                    "Client/Binaries/Win64/Client-Win64-Shipping.exe",
                    srv.url + "/exe.bin",
                    len(exe),
                    md5=hashlib.md5(exe).hexdigest(),
                ),
                dd.RemoteFile(
                    (THIRDPARTY / "KRSDKRes" / "KRSDK.bin").as_posix(),
                    srv.url + "/sdk.bin",
                    len(sdk),
                    md5=hashlib.md5(sdk).hexdigest(),
                ),
            ),
            exe="Client-Win64-Shipping.exe",
        )

    monkeypatch.setattr(direct.WutheringWavesBackend, "plan_factory", staticmethod(plan))
    backend = _backend(tmp_path)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda strict: None)

    def ensure_prefix() -> None:
        (backend.prefix() / "drive_c").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(backend, "_ensure_direct_prefix", ensure_prefix)
    yield backend, srv
    srv.close()


def test_check_and_repair_do_not_treat_the_flag_as_a_leftover(synced, monkeypatch):
    """The flag is not in the game's file list: Check, Repair and the leftover count must leave
    it alone, and the record of installed files must never name it."""
    backend, _srv = synced
    backend.install()
    root = backend.install_dir()
    _launch(backend, monkeypatch)
    flag = root / FLAG
    assert flag.is_file()

    assert backend.verify()["verified"] is True
    assert "leftover_files" not in backend.status().data
    assert not [name for name in installedfiles.read(root, "wuwa") if "usebitmap" in name.lower()]

    backend.repair()

    assert flag.is_file(), "Repair must not delete a file the game's file list does not name"
    assert backend.verify()["verified"] is True
    assert "leftover_files" not in backend.status().data
