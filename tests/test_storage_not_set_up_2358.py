# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2358: a game folder or prefix Nadare has not made yet is not a missing drive.

``owned_paths`` is written when a game is added, before its folders exist, so on its own it
is no proof that anything was installed there. Only a library folder that is itself gone or
empty says the drive is gone.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core.config import Config


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nadare.core import storage

    for name in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / f"xdg_{name.lower()}"))
    fstab = tmp_path / "fstab"
    fstab.write_text("", encoding="utf-8")
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("22 1 0:20 / / rw,relatime - ext4 /dev/sda1 rw\n", encoding="utf-8")
    monkeypatch.setattr(storage, "FSTAB", fstab)
    monkeypatch.setattr(storage, "MOUNTINFO", mountinfo)
    storage.clear_cache()


def test_prefix_not_made_yet_next_to_an_installed_game_is_not_a_missing_drive(
    tmp_path, monkeypatch
):
    """Mongil added by an older build in a custom library: game files there, prefix comes later."""
    from nadare.core import storage

    _env(tmp_path, monkeypatch)
    game = tmp_path / "games" / "Nadare" / "Mongil Star Dive"
    (game / "install").mkdir(parents=True)
    (game / "install" / "STARDIVE.exe").write_bytes(b"MZ")
    prefix = game / "prefix"
    profile = {
        "backend": "direct-mongil",
        "install_dir": str(game / "install"),
        "prefix": str(prefix),
        "owned_paths": {"prefix": str(prefix)},
        "owned_trees": ["prefix"],
    }
    assert (
        storage.check_profile_storage(
            profile, install_dir=game / "install", prefix=prefix, profile_name="mongil"
        )
        is None
    )


def test_game_added_but_never_installed_in_the_default_library_is_not_a_missing_drive(
    tmp_path, monkeypatch
):
    """Honkai: Star Rail added, never installed: its profiles/<name> folder does not exist."""
    from nadare.core import paths, storage

    _env(tmp_path, monkeypatch)
    home = paths.profiles_dir() / "honkai-star-rail"
    install, prefix = home / "install", home / "prefix"
    assert not home.exists()
    profile = {
        "backend": "direct-hsr",
        "install_dir": str(install),
        "prefix": str(prefix),
        "owned_paths": {"install_dir": str(install), "prefix": str(prefix)},
    }
    assert (
        storage.check_profile_storage(
            profile, install_dir=install, prefix=prefix, profile_name="honkai-star-rail"
        )
        is None
    )


def test_game_folder_not_made_yet_in_a_present_custom_library_is_not_a_missing_drive(
    tmp_path, monkeypatch
):
    from nadare.core import storage

    _env(tmp_path, monkeypatch)
    library = tmp_path / "games" / "Nadare"
    (library / "Other Game" / "install").mkdir(parents=True)
    game = library / "New Game"
    profile = {
        "install_dir": str(game / "install"),
        "prefix": str(game / "prefix"),
        "owned_paths": {"install_dir": str(game / "install"), "prefix": str(game / "prefix")},
    }
    assert (
        storage.check_profile_storage(
            profile, install_dir=game / "install", prefix=game / "prefix", profile_name="new"
        )
        is None
    )


def test_an_unplugged_library_drive_is_still_a_missing_drive(tmp_path, monkeypatch):
    """The whole library folder is gone (drive not mounted): still refused, as #2331 wants."""
    from nadare.core import storage

    _env(tmp_path, monkeypatch)
    (tmp_path / "games").mkdir()  # the empty mount point
    game = tmp_path / "games" / "Nadare" / "Mongil Star Dive"
    profile = {
        "install_dir": str(game / "install"),
        "prefix": str(game / "prefix"),
        "owned_paths": {"install_dir": str(game / "install"), "prefix": str(game / "prefix")},
    }
    problem = storage.check_profile_storage(
        profile, install_dir=game / "install", prefix=game / "prefix", profile_name="mongil"
    )
    assert problem is not None
    assert problem.reason == "missing_folder"


def test_the_fresh_add_marker_uses_the_name_nadare_writes():
    from nadare.core import libraries, storage

    assert storage._GAME_MANIFEST == libraries.MANIFEST_NAME


def test_direct_game_added_but_not_installed_shows_not_installed(tmp_path, monkeypatch):
    """Status for a game added but never installed: Not installed, not a drive error."""
    from nadare.backends.direct_wuwa import WutheringWavesBackend
    from nadare.core import paths
    from nadare.core.backends import BackendContext

    _env(tmp_path, monkeypatch)
    cfg = Config(path=tmp_path / "config.json")
    cfg.data["profiles"] = {}
    home = paths.profiles_dir() / "wuwa"
    cfg.add_profile(
        "wuwa",
        backend="direct-wuwa",
        install_dir=str(home / "install"),
        prefix=str(home / "prefix"),
        owned_paths={"install_dir": str(home / "install"), "prefix": str(home / "prefix")},
    )
    st = WutheringWavesBackend(BackendContext("wuwa", cfg.profiles["wuwa"], cfg)).status()
    assert not st.data.get("storage_missing")
    assert st.state != "error"
