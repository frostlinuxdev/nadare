# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Find a game's own logs, so "Save logs as zip" can carry them (2026-11-26).

Nadare's launch log shows what Nadare and the runner printed. Why a game stopped is often only
in files the game, Proton or DXVK wrote themselves:

- Unity games write under ``AppData/LocalLow/<company>/<product>/`` in the prefix;
- Unreal games write ``Saved/Logs/*.log`` in the install or under ``AppData/Local/<game>/``;
- ``PROTON_LOG=1`` writes ``steam-<id>.log`` and ``DXVK_LOG_PATH`` the ``<exe>_d3d11.log``
  family, both into the prefix folder when a user points them there.

The search is generic, so every game is covered without a per-game list. It never follows a
symlink, looks only at ``.log`` files written in the last week, stops in each place after a fixed
number of folder entries (an install can hold 85,000 files) and keeps only the newest few.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import location

MAX_FILES = 8
MAX_AGE_DAYS = 7
MAX_ENTRIES = 20_000
#: How deep below LocalLow a Unity log sits (``Company/Product/log/x.log`` is 4).
_LOCALLOW_DEPTH = 4
#: Unity's own folder in LocalLow: the downloaded bundles of every Unity game, never a log.
_UNITY_CACHE = "unity"
#: How deep in the install an Unreal ``Saved/Logs`` folder is looked for (``Client/Saved/Logs``).
_INSTALL_DEPTH = 4


@dataclass(frozen=True)
class GameLog:
    """One log file a game wrote, and the name it gets in the zip."""

    path: Path
    name: str
    mtime: float


class _Budget:
    def __init__(self, entries: int) -> None:
        self.left = entries

    def spend(self) -> bool:
        self.left -= 1
        return self.left >= 0


def _entries(folder: Path, budget: _Budget) -> Iterator[os.DirEntry[str]]:
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if not budget.spend():
                    return
                yield entry
    except OSError:
        return


def _is_dir(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _log_file(entry: os.DirEntry[str], oldest: float) -> float | None:
    """The file's mtime when it is a fresh, regular ``.log`` (never through a symlink)."""
    if not entry.name.lower().endswith(".log"):
        return None
    try:
        if not entry.is_file(follow_symlinks=False):
            return None
        mtime = entry.stat(follow_symlinks=False).st_mtime
    except OSError:
        return None
    return mtime if mtime >= oldest else None


def _walk_logs(
    root: Path, depth: int, budget: _Budget, oldest: float
) -> Iterator[tuple[Path, float]]:
    """Every fresh ``.log`` file up to ``depth`` folders below ``root``."""
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and budget.left > 0:
        folder, level = stack.pop()
        for entry in _entries(folder, budget):
            if _is_dir(entry):
                if level < depth and not (level == 0 and entry.name.lower() == _UNITY_CACHE):
                    stack.append((Path(entry.path), level + 1))
                continue
            mtime = _log_file(entry, oldest)
            if mtime is not None:
                yield Path(entry.path), mtime


def _unreal_logs(
    root: Path, depth: int, budget: _Budget, oldest: float
) -> Iterator[tuple[Path, float]]:
    """The ``.log`` files of every ``Saved/Logs`` folder up to ``depth`` folders below ``root``."""
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and budget.left > 0:
        folder, level = stack.pop()
        for entry in _entries(folder, budget):
            if not _is_dir(entry):
                continue
            here = Path(entry.path)
            if entry.name == "Saved":
                logs = here / "Logs"
                if logs.is_dir() and not logs.is_symlink():
                    for item in _entries(logs, budget):
                        mtime = _log_file(item, oldest)
                        if mtime is not None:
                            yield Path(item.path), mtime
                continue
            if level < depth:
                stack.append((here, level + 1))


def _real_dir(path: Path) -> bool:
    """True when ``path`` is a real directory, never a symlink (#2267)."""
    try:
        return not path.is_symlink() and path.is_dir()
    except OSError:
        return False


def _users(prefix: Path, budget: _Budget) -> Iterator[Path]:
    drive = prefix / "drive_c"
    if not _real_dir(drive):
        pfx = prefix / "pfx"
        if not (_real_dir(pfx) and _real_dir(pfx / "drive_c")):
            return
        drive = pfx / "drive_c"  # a Proton compatdata folder (#1875 review)
    users = drive / "users"
    if not _real_dir(users):
        return
    for entry in _entries(users, budget):
        if _is_dir(entry) and entry.name.lower() != "public":
            yield Path(entry.path)


def _named(path: Path, base: Path, label: str) -> str:
    return f"{label}/{path.relative_to(base).as_posix()}"


def find(
    install: Path | None,
    prefix: Path | None,
    *,
    now: float | None = None,
    max_files: int = MAX_FILES,
    max_age_days: float = MAX_AGE_DAYS,
    max_entries: int = MAX_ENTRIES,
) -> list[GameLog]:
    """The newest logs the game, Proton and DXVK wrote for one game, newest first."""
    oldest = (time.time() if now is None else now) - max_age_days * 86400
    budget = _Budget(max_entries)
    found: dict[str, GameLog] = {}

    def add(path: Path, name: str, mtime: float) -> None:
        kept = found.get(name)
        if kept is None or mtime > kept.mtime:
            found[name] = GameLog(path, name, mtime)

    if prefix is not None and prefix.is_dir():
        for entry in _entries(prefix, budget):  # steam-*.log, <exe>_d3d11.log, ...
            mtime = _log_file(entry, oldest)
            if mtime is not None:
                add(Path(entry.path), f"prefix/{entry.name}", mtime)
        for user in _users(prefix, budget):
            appdata = user / "AppData"
            if not _real_dir(appdata):
                continue
            low = appdata / "LocalLow"
            if _real_dir(low):
                area = _Budget(max_entries)
                for path, mtime in _walk_logs(low, _LOCALLOW_DEPTH, area, oldest):
                    add(path, _named(path, appdata, "prefix/AppData"), mtime)
            local = appdata / "Local"
            if _real_dir(local):
                area = _Budget(max_entries)
                for path, mtime in _unreal_logs(local, 1, area, oldest):
                    add(path, _named(path, appdata, "prefix/AppData"), mtime)
    if install is not None and install.is_dir():
        area = _Budget(max_entries)
        for path, mtime in _unreal_logs(install, _INSTALL_DEPTH, area, oldest):
            add(path, _named(path, install, "install"), mtime)

    newest = sorted(found.values(), key=lambda item: item.mtime, reverse=True)
    return newest[:max_files]


#: A key that names an account (``uid: 123``, ``uid=123``, ``"accountId":"123"``). SDK logs print
#: these freely; the usual redaction only knows tokens and passwords. A key and value quoted as
#: JSON escaped inside another string (``\"cuid\":\"123\"``) count too (#2157). So do a numbered
#: copy (``LOGIN_UID_2``), the sign-in name and the ``aid``/``mid``/``combo_id`` ids that SDK logs
#: on the test machines carry; ``aid``/``mid`` only whole or after a separator (``paid`` stays).
_ACCOUNT_VALUE = re.compile(
    r"""(?ix)
    (\b(?:[a-z_-]{0,24}?(?:uid|guid|hgid|open[_-]?id|user[_-]?id|account[_-]?id|device[_-]?id|
          unique[_-]?id|unique[_-]?identifier|distinct[_-]?id|player[_-]?id|role[_-]?id|
          combo[_-]?id)|
          (?:[a-z]{1,16}[_-])?(?:aid|mid)|
          (?:user|nick|login|account)[_-]?name|phone|mobile|
          (?:e[_-]?)?mail(?:[_-]?addr(?:ess)?)?)(?:[_-]\d{1,2})?\b
          (?:\\?")?\s*[:=]\s*(?:\\?")?)
    ((?<=")[^"\\\n]+|'[^'\n]+'|[^\s",}\]\\]+)
    """
)
#: A JSON web token anywhere in a line.
_JWT = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}")

#: A bare session blob (#2157). 32 characters is the shortest common encoding of a 128-bit
#: session id or key (32 hex digits; 24 random bytes in base64), and longer than the build
#: numbers, short hashes and Wine addresses (16 hex digits at most) a game log is full of.
_HEX_BLOB = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
_B64_BLOB = re.compile(r"(?<![A-Za-z0-9+/_=-])[A-Za-z0-9+/_-]{32,}={0,2}(?![A-Za-z0-9+/_=-])")
_HEX_ONLY = re.compile(r"[0-9a-fA-F]+")
#: A line that says its hex value is a hash (an asset bundle's, a download's) keeps it.
_HASH_LABEL = re.compile(
    r"(?i)(?<![a-z])(?:sha-?\d*|md5|crc\d*|hash|checksum|digest|commit|git|revision)(?![a-z])"
)
#: Readable words in a run: a path or a CamelCase name is mostly words, a random blob is not.
_WORD = re.compile(r"[A-Z]?[a-z]{3,}|[A-Z]{2,}(?=[A-Z][a-z])")


def _kind(char: str) -> int:
    return 0 if char.isupper() else 1 if char.islower() else 2


def _random_looking(body: str) -> bool:
    """True for a generated blob, False for a path, a name or a dated file name.

    A random base64 run switches between upper case, lower case and digits at about two in three
    neighbouring characters; names and paths switch at about one in four or less, and a CamelCase
    name with digits in it (``D3D11CreateDeviceAndSwapChain``) is mostly words. Measured on random
    16 to 48 byte tokens, about 1 in 700 passes as readable.
    """
    pairs = [(a, b) for a, b in zip(body, body[1:], strict=False) if a.isalnum() and b.isalnum()]
    switches = sum(_kind(a) != _kind(b) for a, b in pairs)
    if switches < 0.3 * max(1, len(pairs)):
        return False
    words = sum(len(word) for word in _WORD.findall(body))
    return words * 3 < len(body) * 2


def _line_of(match: re.Match[str]) -> str:
    text = match.string
    start = text.rfind("\n", 0, match.start()) + 1
    end = text.find("\n", match.end())
    return text[start : len(text) if end < 0 else end]


def _hex_blob(match: re.Match[str]) -> str:
    return match[0] if _HASH_LABEL.search(_line_of(match)) else "<redacted>"


def _b64_blob(match: re.Match[str]) -> str:
    body = match[0].rstrip("=")
    if _HEX_ONLY.fullmatch(body):
        return match[0]  # hex: _hex_blob already decided, by the line's hash label
    return "<redacted>" if _random_looking(body) else match[0]


_PLAYER_NAME = re.compile(r'(?i)(\bname\s*=\s*)(?:"[^"\n]*"|[^\s,]+)')


def mask_accounts(text: str) -> str:
    """Mask account fields in mixed launcher and game output, preserving hashes."""
    def clean(line: str) -> str:
        if not _ACCOUNT_VALUE.search(line):
            return line
        line = _ACCOUNT_VALUE.sub(lambda m: f"{m.group(1)}<redacted>", line)
        return _PLAYER_NAME.sub(lambda m: f"{m.group(1)}<redacted>", line)

    return "\n".join(clean(line) for line in text.split("\n"))


def mask(text: str) -> str:
    """Hide account names and ids, JSON web tokens and session blobs in a game's own log."""
    out = mask_accounts(text)
    out = _JWT.sub("<redacted>", out)
    out = _HEX_BLOB.sub(_hex_blob, out)
    return _B64_BLOB.sub(_b64_blob, out)


#: An account id in a game log's folder or file name (``uid_918273645/``, ``account-55667788``):
#: an id is at least five digits, so dated names (``2026_11_26_07_09_32.log``) stay (#2157).
_NAME_ID = re.compile(
    r"(?i)((?:c?uid|user|account|player|role|open[_-]?id)(?:[_-]?id)?[_-]?)(\d{5,})(?!\d)"
)


def mask_name(name: str) -> str:
    """Hide an account id or a session blob in a game log's path inside the zip (#2157)."""
    name = re.sub(r"(^|^game:|[\\/])\d{5,}(?=[\\/])", r"\1<id>", name)
    return mask(_NAME_ID.sub(lambda m: f"{m.group(1)}<id>", name)).replace("<redacted>", "<id>")


def folders(
    profile: Mapping[str, Any], *, name: str | None = None
) -> tuple[Path | None, Path | None]:
    """The game's install and prefix folders from its profile (``None`` when unset).

    With ``name`` a profile that never set its prefix gets the one its backend uses by default
    (``<profiles>/<name>/prefix``), when that folder exists (#1875 review).
    """

    def path(*keys: str) -> Path | None:
        for key in keys:
            value = location._setting(profile, key)
            if value:
                return Path(os.path.expanduser(value))
        return None

    prefix = path("prefix", "wineprefix")
    if prefix is None and name:
        from . import backends, paths

        default = backends.wine_prefix(profile, paths.profiles_dir() / name)
        prefix = default if default.is_dir() else None
    return path("install_dir"), prefix


__all__ = ["MAX_FILES", "GameLog", "find", "folders", "mask", "mask_name"]
