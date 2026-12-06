# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#1975: an imported HoYo install (no Nadare record) reads its version from config.ini."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import winegame as wg
from nadare.backends.direct import (
    GenshinBackend,
    Hi3Backend,
    PetitPlanetBackend,
    StarRailBackend,
    ZenlessBackend,
)
from nadare.backends.direct_games import EndfieldBackend
from nadare.core import hoyoconfig

HOYO = [
    (GenshinBackend, "direct-genshin"),
    (StarRailBackend, "direct-hsr"),
    (ZenlessBackend, "direct-zzz"),
    (Hi3Backend, "direct-hi3"),
    (PetitPlanetBackend, "direct-petit-planet"),
]

CONFIG = "[general]\nchannel=1\ncps=hyp_hoyoverse\ngame_version={v}\nsub_channel=0\nsdk_version=\n"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr(wg.vcredist, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(wg.runners, "installed_pinned", lambda family="dwproton": None)


# --------------------------------------------------------------------------- reader
def test_reads_game_version(tmp_path) -> None:
    (tmp_path / "config.ini").write_text(CONFIG.format(v="5.2.0"), encoding="utf-8")
    assert hoyoconfig.read_game_version(tmp_path) == "5.2.0"


def test_reads_a_bom_and_crlf_file(tmp_path) -> None:
    (tmp_path / "config.ini").write_bytes(
        ("﻿" + CONFIG.format(v="3.1.0")).replace("\n", "\r\n").encode()
    )
    assert hoyoconfig.read_game_version(tmp_path) == "3.1.0"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not an ini at all",
        "[general]\ngame_version=\n",
        "[general]\ngame_version=../../etc\n",
        "[general]\ngame_version=5.2.0 beta\n",
        "[other]\ngame_version=5.2.0\n",
        "[general]\ngame_version=5.2.0\n[general]\ngame_version=5.3.0\n",  # duplicate section
        "[general]\ngame_version=" + "1." * 40 + "0\n",
    ],
)
def test_unusable_files_give_none(tmp_path, text) -> None:
    (tmp_path / "config.ini").write_text(text, encoding="utf-8")
    assert hoyoconfig.read_game_version(tmp_path) is None


def test_missing_file_and_folder_give_none(tmp_path) -> None:
    assert hoyoconfig.read_game_version(tmp_path) is None
    assert hoyoconfig.read_game_version(tmp_path / "nope") is None
    assert hoyoconfig.read_game_version(None) is None


def test_a_huge_or_binary_file_gives_none(tmp_path) -> None:
    (tmp_path / "config.ini").write_bytes(b"[general]\ngame_version=1.0.0\n" + b"x" * (1 << 20))
    assert hoyoconfig.read_game_version(tmp_path) is None
    (tmp_path / "config.ini").write_bytes(b"\xff\xfe\x00\x00garbage\x00")
    assert hoyoconfig.read_game_version(tmp_path) is None


def test_a_directory_or_symlink_named_config_ini_is_not_read(tmp_path) -> None:
    (tmp_path / "config.ini").mkdir()
    assert hoyoconfig.read_game_version(tmp_path) is None
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "real.ini").write_text(CONFIG.format(v="5.2.0"), encoding="utf-8")
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / "config.ini").symlink_to(other / "real.ini")
    assert hoyoconfig.read_game_version(inst) is None


# --------------------------------------------------------------------------- backends
def _installed(cls, kind, tmp_path):
    backend = cls(make_context(tmp_path, kind, {"title": "t"}))
    write_exe(backend.direct_target(), "MZ")
    return backend


@pytest.mark.parametrize("cls,kind", HOYO)
def test_an_imported_install_shows_its_version_and_the_update(cls, kind, tmp_path) -> None:
    backend = _installed(cls, kind, tmp_path)
    (backend.install_dir() / "config.ini").write_text(CONFIG.format(v="4.6.0"), encoding="utf-8")
    backend._write_latest("4.7.0")
    status = backend.status()
    assert status.version == "4.6.0"
    assert status.data["update_available"] is True
    assert not (backend.install_dir() / wg.VERSION_FILE).exists()  # reading only: nothing written


@pytest.mark.parametrize("cls,kind", HOYO)
def test_nadares_own_record_wins_over_config_ini(cls, kind, tmp_path) -> None:
    backend = _installed(cls, kind, tmp_path)
    (backend.install_dir() / "config.ini").write_text(CONFIG.format(v="4.0.0"), encoding="utf-8")
    backend._write_version_file("4.6.0", backend.game_tag)
    assert backend._read_version_file()["version"] == "4.6.0"


@pytest.mark.parametrize("cls,kind", HOYO)
def test_no_record_and_no_config_is_still_unknown(cls, kind, tmp_path) -> None:
    backend = _installed(cls, kind, tmp_path)
    assert backend._read_version_file() is None


def test_a_non_hoyo_game_ignores_a_config_ini(tmp_path) -> None:
    backend = _installed(EndfieldBackend, "direct-endfield", tmp_path)
    (backend.install_dir() / "config.ini").write_text(CONFIG.format(v="1.0.0"), encoding="utf-8")
    assert backend._read_version_file() is None


@pytest.mark.parametrize("cls,kind", HOYO)
def test_an_interrupted_install_does_not_borrow_the_config_version(cls, kind, tmp_path) -> None:
    """A half-done Nadare install keeps its marker: config.ini must not make it look done."""
    backend = _installed(cls, kind, tmp_path)
    (backend.install_dir() / "config.ini").write_text(CONFIG.format(v="4.6.0"), encoding="utf-8")
    backend._write_install_marker()
    assert backend._read_version_file() is None
