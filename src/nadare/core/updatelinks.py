# SPDX-License-Identifier: GPL-3.0-or-later
"""Track Nadare's own version links separately from its one-update backup (#2452)."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from . import atomicfile, folderproof, paths, shortcuts

log = logging.getLogger(__name__)
_VERSION = re.compile(r"Nadare-[0-9]+(?:\.[0-9]+)+(?:[ab][0-9]+)?-x86_64\.AppImage")
_RECORD = "selfupdate-links.json"


def load() -> dict[str, str]:
    try:
        value = json.loads(atomicfile.read_regular_text(paths.state_dir() / _RECORD, whole=True))
        if isinstance(value, dict):
            return {key: token for key, token in value.items() if folderproof.valid_token(token)}
        return {}
    except (OSError, ValueError):
        return {}


def save(records: dict[str, str]) -> None:
    try:
        atomicfile.write(paths.state_dir() / _RECORD, json.dumps(records), make_parent=True)
    except OSError:
        log.debug("Could not record AppImage links", exc_info=True)


def _proof(token: str) -> Path:
    return paths.state_dir() / "selfupdate-link-proofs" / token


def matches(path: Path, token: str | None) -> bool:
    """Compare two live names for the same symlink, never a saved inode number."""
    if not token or not _VERSION.fullmatch(path.name):
        return False
    try:
        return path.is_symlink() and os.path.samestat(path.lstat(), _proof(token).lstat())
    except OSError:
        return False


def remember(staged: Path, alias: Path) -> str | None:
    """Pin the symlink itself before publication, so its inode cannot be reused (#2452)."""
    if not _VERSION.fullmatch(alias.name):
        return None
    token = folderproof.new_token()
    proof = _proof(token)
    try:
        proof.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.link(staged, proof, follow_symlinks=False)
        return token
    except OSError:
        # State on another drive or no hard-link support. Keep the alias indefinitely.
        log.debug("Could not prove ownership of an AppImage link", exc_info=True)
        return None


def forget(token: str | None) -> None:
    if token:
        proof = _proof(token)
        try:
            if proof.is_symlink():
                proof.unlink()
        except OSError:
            log.debug("Could not remove an AppImage link proof", exc_info=True)


def _referenced(names: set[str]) -> set[str]:
    # Search the basename even in hand-written entries and quoted binary VDF fields.
    # A false match merely keeps a link. Never rewrite Steam's files.
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    menu = shortcuts.applications_dir()
    folders = (shortcuts.desktop_dir(), menu, config / "autostart")
    files = shortcuts.find_steam_shortcut_files()
    for folder in folders:
        if folder.is_dir():
            if folder == menu:
                files.extend(folder.rglob("*.desktop"))
            else:
                files.extend(p for p in folder.iterdir() if p.suffix == ".desktop")
    used = set()
    for path in files:
        try:
            text = atomicfile.read_regular_text(
                path, max_bytes=16 << 20, errors="replace", whole=True
            )
        except FileNotFoundError:
            continue
        used.update(name for name in names if name in text)
    return used


def tidy(running: Path) -> None:
    records = load()
    if not records:
        return
    try:
        current = running.resolve(strict=True)
        active = {running.name, *(Path(os.environ.get(k, "")).name for k in ("APPIMAGE", "ARGV0"))}
        candidates = [
            path
            for path in map(Path, records)
            if path.parent == current.parent and path.name not in active
        ]
        if not candidates or not current.is_file():
            return
        used = _referenced({path.name for path in candidates})
        for path in candidates:
            if path.name in used:
                continue
            if matches(path, records[str(path)]) and os.readlink(path) == current.name:
                path.unlink()
                forget(records.pop(str(path)))
        save(records)
    except (OSError, RuntimeError, ValueError):
        log.debug("Could not tidy old AppImage links", exc_info=True)
