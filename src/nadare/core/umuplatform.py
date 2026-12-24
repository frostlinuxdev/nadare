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

A passed check only counts when no sandboxed run could change the files meanwhile (#2719):
each run writes a new mark, and holds :data:`RUN_FILE` shared until its game has ended.
"""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import zlib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import atomicfile, paths
from .download import sha256_file as _sha256

log = logging.getLogger(__name__)

STATE_FILE = "umu-platform-check.json"
#: Every sandboxed run holds this file's ``flock`` shared while its game may write.
RUN_FILE = "umu-platform-check.run"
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
    path = _state_path()
    try:
        atomicfile.write(path, json.dumps(state, sort_keys=True), make_parent=True)
    except OSError as exc:
        # Without a record the next launch outside the Sandbox verifies again. An older one may
        # still say "checked", so it goes; deleting works on a full disk too (#2719).
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.warning("cannot save or drop the Steam Runtime check record: %s", exc)


def _record(state: dict[str, Any], key: str) -> dict[str, Any]:
    value = state.get(key)
    return value if isinstance(value, dict) else {}


def _mark(platforms: Iterable[Path]) -> None:
    """Mark ``platforms`` unchecked. Each mark is new, so a check under way sees it."""
    keys = [str(p) for p in platforms if _top_rows(p.parent, p) is not None]
    if not keys:
        return
    with atomicfile.locked(_state_path()):
        state = _load_state()
        for key in keys:
            state[key] = {**_record(state, key), "unchecked": secrets.token_hex(8)}
        _save_state(state)


def _sandboxed_run_live() -> bool:
    """Whether a sandboxed run holds :data:`RUN_FILE`; yes when that cannot be told."""
    try:
        fd = os.open(paths.state_dir() / RUN_FILE, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


class SandboxedRun:
    """One sandboxed run that can write to ``runtimes``; :meth:`end` once its game is gone.

    The lock is taken before the mark: a check that ends before the mark is undone by it, and
    a later one finds the lock. Nadare's end frees the lock, and bubblewrap ends the game then.
    """

    def __init__(self, runtimes: Iterable[Path]) -> None:
        self._fd = -1
        path = paths.state_dir() / RUN_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
            self._fd = os.open(path, flags, 0o600)
            fcntl.flock(self._fd, fcntl.LOCK_SH)
        except OSError as exc:
            log.warning("cannot note the sandboxed run for the Steam Runtime check: %s", exc)
        _mark(platform for folder in runtimes for platform in _platforms(folder))

    def end(self) -> None:
        fd, self._fd = self._fd, -1
        if fd >= 0:
            os.close(fd)

    def __del__(self) -> None:
        self.end()  # a run dropped without its clean-up must not hold the lock for good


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


def problems(runtime: Path, *, sandboxed: bool) -> list[str]:
    """Platform problems of one runtime folder; a sandboxed launch only marks it unchecked."""
    return check_runtimes((runtime,), sandboxed=sandboxed)


def check_runtimes(
    runtimes: Iterable[Path], *, sandboxed: bool, on_check: Callable[[], None] | None = None,
    failed: set[Path] | None = None,
) -> list[str]:
    """Check all platforms in one pass, announcing the first slow verification only."""
    platforms = [platform for folder in runtimes for platform in _platforms(folder)]
    if sandboxed:
        _mark(platforms)
        return []
    state = _load_state()
    found: list[str] = []
    for platform in platforms:
        runtime = platform.parent
        if _top_rows(runtime, platform) is None:
            continue  # an older runtime without platform lines: nothing to check against
        key = str(platform)
        record = _record(state, key)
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
        _note_result(key, record, None if bad else snapshot)
    return found


def _note_result(key: str, before: dict[str, Any], snapshot: str | None) -> None:
    """Save one check's result; ``before`` is the record it started from, ``None`` a failure."""
    with atomicfile.locked(_state_path()):
        state = _load_state()
        now = _record(state, key)
        if snapshot is not None and now == before and not _sandboxed_run_live():
            state[key] = {"snapshot": snapshot}
        else:
            state[key] = {"unchecked": now.get("unchecked") or True}
        _save_state(state)


__all__ = [
    "LOCK_NAME",
    "RUN_FILE",
    "STATE_FILE",
    "SandboxedRun",
    "check_runtimes",
    "problems",
    "verify",
]
