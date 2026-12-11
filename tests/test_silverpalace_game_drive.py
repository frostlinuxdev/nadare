# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace runs from a drive letter of its own, not through ``Z:`` (#2405).

At first start the game downloads resource packs and unpacks them under its own folder. Its
unpacker refuses the destination when the game folder is seen as ``Z:\\home\\...`` (error 108,
"Failed to extract resources"): the path through ``Z:`` is long, and every pack is downloaded
again without ever being unpacked. Nadare links the game folder as a drive of the prefix, as it
does for Duet Night Abyss (#1608), and names the game folder through that drive in the
publisher launcher's binding, which is the path the launcher starts the game from.
"""

from __future__ import annotations

import hashlib
import json
import os

import pytest
from _backend_helpers import make_context

from nadare.core import backends
from nadare.core import silverpalace_launcher as spl
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)


@pytest.fixture
def prefix(tmp_path):
    root = tmp_path / "prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    devices = root / "dosdevices"
    devices.mkdir()
    os.symlink("../drive_c", devices / "c:")
    os.symlink("/", devices / "z:")
    return root


def _fields(text: str):
    line, digest = text.split("\n")
    assert hashlib.sha256(line.encode("utf-8")).hexdigest() == digest
    return json.loads(line)


# ------------------------------------------------------------ the path the game sees
def test_a_folder_on_a_drive_of_its_own_is_named_through_that_drive(prefix, tmp_path):
    game = tmp_path / "library" / "SilverPalace" / "install"
    game.mkdir(parents=True)
    os.symlink(game, prefix / "dosdevices" / "d:")
    assert sp.windows_path(prefix, game) == "D:\\"
    assert sp.windows_path(prefix, game / "SilverPalace" / "Saved") == "D:\\SilverPalace\\Saved"


def test_the_deepest_drive_wins(prefix, tmp_path):
    game = tmp_path / "data" / "profiles" / "sp" / "install"
    game.mkdir(parents=True)
    os.symlink(tmp_path / "data", prefix / "dosdevices" / "s:")
    os.symlink(game, prefix / "dosdevices" / "d:")
    assert sp.windows_path(prefix, game / "x") == "D:\\x"


def test_without_a_drive_of_its_own_the_folder_stays_on_z(prefix, tmp_path):
    game = tmp_path / "elsewhere"
    game.mkdir()
    os.symlink(tmp_path / "gone", prefix / "dosdevices" / "e:")  # a drive whose folder is gone
    parts = game.resolve().parts[1:]
    assert sp.windows_path(prefix, game) == "Z:\\" + "\\".join(parts)


def test_a_folder_inside_drive_c_stays_on_c(prefix):
    inside = prefix / "drive_c" / "Games" / "Silver Palace"
    inside.mkdir(parents=True)
    assert sp.windows_path(prefix, inside) == "C:\\Games\\Silver Palace"


# ------------------------------------------------------------ Play
@pytest.fixture
def backend(tmp_path, prefix):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    (b.install_dir() / "SilverPalaceClient.exe").write_bytes(b"exe")
    return b


def _fake_launcher(monkeypatch, prefix):
    exe = spl.launcher_path(prefix)

    def ensure(pfx, **_kw):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"stub")
        return exe

    monkeypatch.setattr(spl, "ensure_launcher", ensure)
    return exe


def test_play_links_the_game_folder_as_a_drive(backend, prefix):
    assert backend.game_drive_letter
    backend._ensure_game_drive()
    links = [p for p in (prefix / "dosdevices").iterdir() if p.name not in ("c:", "z:")]
    assert len(links) == 1
    assert os.path.realpath(links[0]) == os.path.realpath(backend.install_dir())


def test_the_launcher_starts_the_game_from_that_drive(backend, monkeypatch, prefix):
    _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.0.0", "silverpalace", {})
    backend._ensure_game_drive()
    backend._direct_argv(backend.direct_target())
    folder = _fields(spl.binding_path(prefix).read_text(encoding="utf-8"))[0]["SilverPalacerPath"]
    assert not folder.upper().startswith("Z:")
    assert folder == backend.game_drive_letter.upper() + ":\\"


def test_an_old_binding_through_z_is_rewritten(backend, monkeypatch, prefix):
    # Installs made by 0.1.0b36 hold a binding through Z:; the next Play must replace it.
    _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.0.0", "silverpalace", {})
    backend._direct_argv(backend.direct_target())
    before = _fields(spl.binding_path(prefix).read_text(encoding="utf-8"))[0]["SilverPalacerPath"]
    assert before.upper().startswith("Z:")
    backend._ensure_game_drive()
    backend._direct_argv(backend.direct_target())
    after = _fields(spl.binding_path(prefix).read_text(encoding="utf-8"))[0]["SilverPalacerPath"]
    assert after == backend.game_drive_letter.upper() + ":\\"
