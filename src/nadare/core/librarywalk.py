# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only catalog discovery for Add library and Find games."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from dataclasses import replace
from pathlib import Path

from . import gamefinder, gameversion, libraries, steamowned, steamstore
from .directkinds import HELD_BACK_KINDS
from .libraries import Candidate, GameSpec

# Allow e.g. Heroic/Prefixes/Game/pfx, then Program Files/Publisher/Game inside drive_c.
_DEPTH = 4


def describe(game: Candidate, spec: GameSpec | None = None) -> Candidate:
    """Read the same files the backend will use when the player first checks for updates."""
    install = game.install_dir
    complete = True
    if install is not None:
        marker = install / gameversion.INCOMPLETE_MARKER
        complete = install.is_dir() and not gameversion.marker_present(marker)
        if complete and spec and spec.exes:
            complete = libraries._find_file(install, spec.exes, 2)
    version = gamefinder._read_version(install, game.prefix, game.kind)
    return replace(game, complete=complete, version=version)


def _steam_games(apps: Path) -> Iterator[Candidate]:
    """Match only Steam tiles Nadare offers, by app ID and an installed common folder."""
    common = apps / "common"
    if common.is_symlink():
        return
    for game in steamstore.store_games():
        raw = gameversion._read_small(apps / f"appmanifest_{game.app_id}.acf", 1024 * 1024)
        if not raw:
            continue
        match = steamowned._INSTALLDIR.search(raw.decode("utf-8", errors="replace"))
        if not match:
            continue
        name = match[1]
        if not name or name in (".", "..") or "/" in name or "\x00" in name:
            continue
        folder = common / name
        if not folder.is_symlink() and folder.is_dir() and os.access(folder, os.R_OK | os.X_OK):
            yield Candidate(folder, game.kind, game.title, None, None, ())


def _matches(spec: GameSpec, folder: Path, files: set[str], dirs: set[str]) -> bool:
    for name in spec.exes:
        relative = name.replace("\\", "/")
        if "/" not in relative:
            if relative.casefold() in files:
                return True
        elif relative.split("/", 1)[0] in dirs and libraries.exe_at_path(folder, name):
            return True
    return False


def _healthy_prefix(drive: Path) -> bool:
    registry = drive.parent / "system.reg"
    if not registry.is_symlink() and registry.is_file():
        return True
    return any(
        not (drive / name).is_symlink() and (drive / name).is_dir()
        for name in ("windows", "Windows")
    )


def _nadare_hd(folder: Path) -> bool:
    """Nadare's own NTE HD download, before the launcher was ever opened (#2829)."""
    record = gameversion.read_version_record(folder)
    return record is not None and record.get("game_tag") == "nte-hd"


def _guess(spec: GameSpec, folder: Path, drive: Path | None, bases: list[Path]) -> Candidate:
    if (
        spec.kind == "direct-nte"
        and folder.name in ("fhd", "hd")
        and ((folder.parent / "NTEGlobal").is_dir() or _nadare_hd(folder))
    ):
        folder = folder.parent  # one edition of the game: the game is all of it
    game_dir = install = folder
    prefix = drive.parent if drive is not None and _healthy_prefix(drive) else None
    # Preserve the original Nadare layout when the executable lives below install/.
    for base in bases:
        if base not in folder.parents:
            continue
        parts = folder.relative_to(base).parts
        if len(parts) >= 2 and parts[1] == "install":
            game_dir = base / parts[0]
            install = game_dir / "install"
            if (
                libraries._unlinked(game_dir, Path("prefix/drive_c"))
                and (game_dir / "prefix/drive_c").is_dir()
            ):
                prefix = game_dir / "prefix"
            break
    return Candidate(game_dir, spec.kind, spec.title or spec.kind, install, prefix, ())


def find(config, root: Path, specs: Iterable[GameSpec]) -> list[Candidate]:
    usable = [
        spec
        for spec in specs
        if spec.kind not in HELD_BACK_KINDS and libraries._catalog_kind(spec.kind) and spec.exes
    ]
    used = libraries._used_folders(config.profiles)
    installed = steamstore.installed_kinds(config.profiles)
    bases = libraries._game_bases(root)
    steam: set[Path] = set()

    def visit(folder: Path, left: int, drive: Path | None = None) -> Iterator[Candidate]:
        if folder in used or folder in steam:
            return
        try:
            files, dirs = set(), set()
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name == libraries.MANIFEST_NAME and folder.parent in bases:
                        return  # even a damaged manifest must not be guessed over
                    if entry.is_dir(follow_symlinks=False):
                        dirs.add(entry.name)
                    elif entry.is_file(follow_symlinks=False):
                        files.add(entry.name.casefold())

            if folder.name.casefold() == "steamapps":
                for game in _steam_games(folder):
                    steam.add(game.game_dir)
                    if game.kind not in installed and game.game_dir not in used:
                        yield game

            matches = [s for s in usable if _matches(s, folder, files, dirs)]
            if matches:
                # Two publishers can ship the same program. Prefer the matching layout.
                spec = next((s for s in matches if s.install_subdir == folder.name), matches[0])
                if spec.kind not in installed:
                    candidate = _guess(spec, folder, drive, bases)
                    if not any(candidate.game_dir in path.parents for path in used):
                        yield describe(candidate)

            for name in sorted(dirs):
                child = folder / name
                if name == "drive_c" and drive is None:
                    yield from visit(child, _DEPTH, child)
                elif name == "install" and folder.parent in bases:
                    yield from visit(child, 2, drive)  # legacy install/bin/... layouts
                elif left and not (folder.name == "drive_c" and name.casefold() == "windows"):
                    yield from visit(child, left - 1, drive)
        except OSError:
            return  # unreadable, vanished or outside the sandbox

    return gamefinder.best_candidates(visit(root, _DEPTH))
