# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Verify a umu runtime's platform files before a launch outside the Sandbox (#2099).

The ``*_platform_*`` folder of a runtime stays writable in the Sandbox: pressure-vessel
hard-links its files into ``var``, which only works on the same writable mount (#2012). A
sandboxed game could therefore change a library or plant a file (a ``.pth`` that the
runtime's Python runs) that the next game with the Sandbox off would load.

The platform lists its own files in ``usr-mtree.txt.gz`` (sha256 per file). That list lies in
the writable folder, but its own sha256 is in the runtime's top ``mtree.txt.gz``, which the
Sandbox mounts read-only. So :func:`verify` checks the list against the top one, then every
path under ``files/`` against the list: nothing unlisted, files hash-equal, links unchanged.

That takes 2-3 s for the 650 MB steamrt4 platform, so it runs only when needed. Timestamps
cannot say so (a game can set an mtime back; pressure-vessel's hard links change every
ctime), but Nadare knows which launches were sandboxed: each one marks the platform
unchecked, and the next launch outside the Sandbox verifies first. A changed stat snapshot
(a umu update, anything else) also verifies. The marks live in Nadare's state folder, which
the Sandbox hides with the rest of home.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import stat
import zlib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import atomicfile, paths

STATE_FILE = "umu-platform-check.json"
#: pressure-vessel locks this file; its contents are not the listed ones and nothing runs it.
LOCK_NAME = ".ref"
_LIST_LIMIT = 64 * 1024 * 1024
_ESCAPE = re.compile(rb"\\([0-7]{3})")


def _unescape(text: str) -> str:
    raw = _ESCAPE.sub(lambda m: bytes([int(m.group(1), 8) & 0xFF]), text.encode("latin-1"))
    return os.fsdecode(raw)


def _entries(path: Path) -> list[tuple[str, dict[str, str]]]:
    """``(relative path, keywords)`` for each ``./...`` line of an mtree file."""
    rows: list[tuple[str, dict[str, str]]] = []
    read = 0
    with gzip.open(path, "rt", encoding="latin-1") as fh:
        for line in fh:
            read += len(line)
            if read > _LIST_LIMIT:
                raise ValueError("file list too large")
            if not line.startswith("./"):
                continue
            first, *rest = line.split()
            words = dict(word.split("=", 1) for word in rest if "=" in word)
            for flag in rest:
                if "=" not in flag:
                    words[flag] = ""
            rows.append((_unescape(first[2:]), words))
    return rows


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _top_rows(runtime: Path, platform: Path) -> dict[str, dict[str, str]] | None:
    """The top list's lines below ``platform`` (by name inside it), or None without any."""
    try:
        rows = _entries(runtime / "mtree.txt.gz")
    except (OSError, EOFError, zlib.error, ValueError):
        return None
    prefix = platform.name + "/"
    own = {rel[len(prefix) :]: words for rel, words in rows if rel.startswith(prefix)}
    # Without the platform list's own hash there is nothing trusted to check the files with.
    return own if own.get("usr-mtree.txt.gz", {}).get("sha256") else None


def verify(platform: Path, runtime: Path) -> list[str]:
    """What in ``platform`` differs from the runtime's lists (empty when it matches)."""
    top = _top_rows(runtime, platform)
    if top is None:
        return [f"{platform}: not in the runtime's file list"]
    found: list[str] = []
    try:
        names = set(os.listdir(platform))
    except OSError as exc:
        return [f"{platform}: {exc.strerror}"]
    for extra in sorted(names - set(top)):
        found.append(f"{platform}: unexpected {extra}")
    for name, words in sorted(top.items()):
        if "/" in name or "sha256" not in words:
            continue
        try:
            same = _sha256(platform / name) == words["sha256"]
        except OSError:
            same = False
        if not same:
            found.append(f"{platform}: {name} differs from the runtime's list")
    if found:
        return found
    try:
        rows = _entries(platform / "usr-mtree.txt.gz")
    except (OSError, EOFError, zlib.error, ValueError):
        return [f"{platform}: usr-mtree.txt.gz cannot be read"]
    return _verify_files(platform / "files", rows)


def _verify_files(files: Path, rows: list[tuple[str, dict[str, str]]]) -> list[str]:
    listed: dict[str, dict[str, str]] = {}
    blob_dirs: set[str] = set()
    for rel, words in rows:
        listed[rel] = words
        contents = words.get("contents", "")
        if contents.startswith("./"):
            blob = _unescape(contents[2:])
            listed[blob] = {"type": "file", "sha256": words.get("sha256", "")}
            parent = os.path.dirname(blob)
            while parent:
                blob_dirs.add(parent)
                parent = os.path.dirname(parent)
    found: list[str] = []
    for top, dirs, names in os.walk(files):
        for name in dirs + names:
            full = os.path.join(top, name)
            rel = os.path.relpath(full, files)
            problem = _check_one(full, rel, listed.get(rel), rel in blob_dirs)
            if problem:
                found.append(f"{files}: {rel} {problem}")
                if len(found) >= 5:
                    return found
    return found


def _check_one(full: str, rel: str, words: dict[str, str] | None, blob_dir: bool) -> str:
    try:
        info = os.lstat(full)
    except OSError:
        return "cannot be read"
    if words is None:
        return "" if blob_dir and stat.S_ISDIR(info.st_mode) else "is not in the runtime"
    kind = words.get("type", "")
    if stat.S_ISDIR(info.st_mode):
        return "" if kind == "dir" or blob_dir else "is a folder in place of a " + kind
    if stat.S_ISLNK(info.st_mode):
        if kind != "link":
            return "is a link in place of a " + kind
        return "" if os.readlink(full) == _unescape(words.get("link", "")) else "points elsewhere"
    if not stat.S_ISREG(info.st_mode) or kind != "file":
        return "has the wrong type"
    if rel == LOCK_NAME:
        return ""
    try:
        return "" if _sha256(Path(full)) == words.get("sha256") else "was changed"
    except OSError:
        return "cannot be read"


def _snapshot(platform: Path) -> str:
    """A cheap digest of every path's type, size and mtime (about 0.07 s).

    It only notices changes made outside the Sandbox (a umu update); what a sandboxed game
    changes is caught by the unchecked mark, since a game can set an mtime back.
    """
    digest = hashlib.sha256()
    for top, dirs, names in os.walk(platform):
        dirs.sort()
        for name in sorted(names) + dirs:
            full = os.path.join(top, name)
            try:
                info = os.lstat(full)
            except OSError:
                continue
            digest.update(
                f"{os.path.relpath(full, platform)}\0{stat.S_IFMT(info.st_mode)}\0"
                f"{info.st_size}\0{info.st_mtime_ns}\n".encode("utf-8", "surrogateescape")
            )
    return digest.hexdigest()


def _state_path() -> Path:
    return paths.state_dir() / STATE_FILE


def _load_state() -> dict[str, Any]:
    try:
        value = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    try:
        atomicfile.write(_state_path(), json.dumps(state, sort_keys=True), make_parent=True)
    except OSError:
        pass  # without a record the next launch outside the Sandbox verifies again


def _platforms(runtime: Path) -> list[Path]:
    try:
        children = sorted(runtime.iterdir())
    except OSError:
        return []
    return [
        child
        for child in children
        if "_platform_" in child.name and child.is_dir() and not child.is_symlink()
    ]


def needs_check(runtime: Path) -> bool:
    """Whether a launch outside the Sandbox has to run :func:`verify` (the slow part)."""
    state = _load_state()
    for platform in _platforms(runtime):
        if _top_rows(runtime, platform) is None:
            continue
        record = state.get(str(platform))
        if not isinstance(record, dict) or record.get("unchecked"):
            return True
        if record.get("snapshot") != _snapshot(platform):
            return True
    return False


def problems(runtime: Path, *, sandboxed: bool) -> list[str]:
    """Platform problems of one runtime folder; a sandboxed launch only marks it unchecked."""
    return check_runtimes((runtime,), sandboxed=sandboxed)


def check_runtimes(
    runtimes: Iterable[Path], *, sandboxed: bool, on_check: Callable[[], None] | None = None,
    failed: set[Path] | None = None,
) -> list[str]:
    """Check all platforms in one pass, announcing the first slow verification only."""
    state = _load_state()
    found: list[str] = []
    changed = False
    platforms = (platform for folder in runtimes for platform in _platforms(folder))
    for platform in platforms:
        runtime = platform.parent
        if _top_rows(runtime, platform) is None:
            continue  # an older runtime without platform lines: nothing to check against
        key = str(platform)
        record = state.get(key) if isinstance(state.get(key), dict) else {}
        if sandboxed:
            if not record.get("unchecked"):
                state[key] = {**record, "unchecked": True}
                changed = True
            continue
        snapshot = _snapshot(platform)
        if not record.get("unchecked") and record.get("snapshot") == snapshot:
            continue
        if on_check is not None:
            on_check()
            on_check = None
        bad = verify(platform, runtime)
        if bad:
            found.extend(bad)
            if failed is not None:
                failed.add(runtime)
            state[key] = {"unchecked": True}
        else:
            state[key] = {"snapshot": snapshot}
        changed = True
    if changed:
        _save_state(state)
    return found


__all__ = ["LOCK_NAME", "STATE_FILE", "check_runtimes", "needs_check", "problems", "verify"]
