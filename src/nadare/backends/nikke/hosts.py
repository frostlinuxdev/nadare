# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Run NIKKE without ``nikke_launcher.exe``: the two Windows helpers and their files.

NIKKE's game expects its publisher launcher at start-up, and the sign-in session
it needs comes from the publisher's INTL service. This module supplies both
pieces so the launcher never runs:

* ``nikke_intlsvc_host.exe`` starts the installed ``intl_service.exe`` (not the
  launcher) and signs in with the saved session. No password, no browser when a
  saved session exists.
* ``nikke_sail_host.exe`` starts ``nikke.exe`` and gives it that session, as the
  launcher would.

Both helpers are built from ``hosts_src/`` (``build_hosts.sh``) and ship
prebuilt; a helper is used only when it matches its pinned digest.

The account session never leaves the profile: the INTL cache lives in the
profile's data directory (files 0600) and the Sail session JSON in a private
directory inside the prefix for the length of one run.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...core import atomicfile
from .session import DEFAULT_GAME_RESOURCE_PATH, GAME_ID, REQUIRED_AUTH_FIELDS, build_session

#: Re-exported for the command-line entry point (``scripts/nikke_launcherless``).
DEFAULT_RESOURCE_PATH = DEFAULT_GAME_RESOURCE_PATH

#: ``--ParentName`` of the launcher whose cache the INTL service reads.
PARENT_NAME = "nikke_launcher"
#: Login channel offered by ``--login``: 6 is the generic third-party OAuth page.
LOGIN_CHANNEL = 6

INTL_HOST_NAME = "nikke_intlsvc_host.exe"
SAIL_HOST_NAME = "nikke_sail_host.exe"
_ASSETS = Path(__file__).resolve().parents[2] / "assets"
INTL_HOST = _ASSETS / INTL_HOST_NAME
SAIL_HOST = _ASSETS / SAIL_HOST_NAME
INTL_HOST_SHA256 = "712a74a6eb5a8e328781fff65ea0f9f3ae982a981f3dd2014cf946b7e0b13965"
SAIL_HOST_SHA256 = "1fd8cf2c04c984346aac378088380b3f5dbc56a893daefdb3766a695d90066a4"
INTL_SOURCE_SHA256 = "34dc98d28cab8a661d5e054955013b73e332f83a43dd7e3005de8d0f721a0a7f"
SAIL_SOURCE_SHA256 = "3d2ff7da2f5175d7cc0578221d7bb2dd86b563d584c7ee5f9702965156128734"
#: The INTL host's exit code when the service will not open the Google page even after the host
#: answered its launcher-only request (launcher 0.0.6.904, 2026-11-26): sign in in the launcher.
INTL_EXIT_LAUNCHER_SIGN_IN = 4

#: Files the INTL service needs to auto-login. Logs and reports are excluded.
#: Without this the copy is not a sign-in (a fresh Google sign-in may have no mmkv yet).
_REQUIRED_CACHE_FILES = ("intl_auth.txt",)

CACHE_FILES = (
    "intl_auth.txt",
    "mmkv/mmkv.default",
    "mmkv/mmkv.default.crc",
    "IntlRemoteConfig",
    "RtRemoteConfig",
    "ApasRemoteConfig",
    "LipassRemoteConfig",
    "IntlCustomConfig.tmp",
)

#: Where the helpers are staged inside the prefix (a path no game code owns).
STAGE_PARTS = ("drive_c", "Games", ".nadare", "nikke")

_SEARCH_MAX_DEPTH = 4
_SEARCH_MAX_DIRS = 20_000


class HostError(RuntimeError):
    """A helper is missing, does not match its pin, or could not be prepared."""


@dataclass(frozen=True)
class GameFiles:
    """The installed game as the Sail host needs it (Windows paths are made later)."""

    launcher_dir: Path
    game_exe: Path
    game_cwd: Path
    resource_dir: Path
    service: Path


# ---------------------------------------------------------------- path helpers


def win_path(prefix: str | Path, path: str | Path) -> str:
    """The Windows path Wine sees for ``path`` under ``prefix``.

    ``drive_c`` is ``C:``. A game installed through a ``dosdevices`` drive
    (the launcher's ``S:``, or a folder the user added) keeps that letter, so
    the game's own configuration still resolves; anything else is ``Z:``.
    """
    prefix = Path(prefix)
    target = Path(path).resolve()
    try:
        inside = target.relative_to((prefix / "drive_c").resolve())
    except ValueError:
        inside = None
    if inside is not None:
        return "C:\\" + "\\".join(inside.parts)

    best: tuple[str, Path, Path] | None = None
    try:
        links = list((prefix / "dosdevices").iterdir())
    except OSError:
        links = []
    for link in links:
        if len(link.name) != 2 or not link.name.endswith(":"):
            continue
        letter = link.name[0].lower()
        if letter in "cz":
            continue
        try:
            root = link.resolve()
            rest = target.relative_to(root)
        except (OSError, ValueError):
            continue
        if best is None or len(root.parts) > len(best[1].parts):
            best = (letter.upper(), root, rest)
    if best is not None:
        return f"{best[0]}:\\" + "\\".join(best[2].parts)
    return "Z:\\" + "\\".join(target.parts[1:])


def _find_named(
    root: Path,
    name: str,
    *,
    want_dir: bool = False,
    skip: Path | None = None,
    max_depth: int = _SEARCH_MAX_DEPTH,
) -> Path | None:
    """First ``name`` under ``root`` (bounded breadth-first).

    Folder links are followed: a game folder moved to another disk and linked back is a normal
    setup (round 5). A linked file is never returned as the program to start (round 6). The
    search is bounded in depth and in folders, so a link loop ends.
    """
    if not root.is_dir():
        return None
    wanted = name.lower()
    seen = 0
    queue: list[tuple[Path, int]] = [(root, 0)]
    while queue and seen < _SEARCH_MAX_DIRS:
        directory, depth = queue.pop(0)
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            seen += 1
            try:
                is_dir = entry.is_dir()
                is_file = entry.is_file()
            except OSError:
                continue
            if entry.name.lower() == wanted and (is_dir if want_dir else is_file):
                if not want_dir and entry.is_symlink():
                    continue  # a moved folder may be a link; the program we start may not
                return entry
            if is_dir and depth < max_depth and entry != skip:
                queue.append((entry, depth + 1))
    return None


def find_game(launcher_exe: str | Path, prefix: str | Path) -> GameFiles | None:
    """Locate the installed game and the INTL service next to ``launcher_exe``.

    The launcher puts the game under its own parent folder (``<root>/NIKKE/game``)
    and the resources under ``<root>/Unity/com_proximabeta_NIKKE``. A game on an
    added drive is found through the prefix's ``dosdevices``.
    """
    launcher_exe = Path(launcher_exe)
    prefix = Path(prefix)
    launcher_dir = launcher_exe.parent
    service = launcher_dir / "intl_service" / "intl_service.exe"
    if not launcher_exe.is_file() or not service.is_file():
        return None

    roots = [launcher_dir.parent]
    try:
        roots.extend(
            link.resolve()
            for link in sorted((prefix / "dosdevices").iterdir())
            if len(link.name) == 2 and link.name.endswith(":") and link.name[0].lower() not in "cz"
        )
    except OSError:
        pass

    game_exe = None
    for root in roots:
        game_exe = _find_named(root, "nikke.exe", skip=launcher_dir)
        if game_exe is not None:
            break
    if game_exe is None:
        return None

    resource_dir = None
    for ancestor in (game_exe.parent, *game_exe.parents[:3]):
        candidate = ancestor / "Unity" / "com_proximabeta_NIKKE"
        if candidate.is_dir():
            resource_dir = candidate
            break
    if resource_dir is None:
        for root in roots:
            resource_dir = _find_named(root, "com_proximabeta_NIKKE", want_dir=True)
            if resource_dir is not None:
                break
    if resource_dir is None:
        # A client-only install has no resources yet: the game creates this folder on its
        # first run. Returning it (which need not exist) keeps the launcherless launch
        # possible instead of falling back to the launcher. The game lives at
        # ``<install root>/NIKKE/game/nikke.exe``, so walk up to that install root.
        install_root = game_exe.parents[2] if len(game_exe.parents) > 2 else game_exe.parent
        resource_dir = install_root / "Unity" / "com_proximabeta_NIKKE"

    return GameFiles(
        launcher_dir=launcher_dir,
        game_exe=game_exe,
        game_cwd=game_exe.parent,
        resource_dir=resource_dir,
        service=service,
    )


# ----------------------------------------------------------------- no links
# The game can write anywhere in its prefix, even in the Sandbox, while Nadare runs outside it:
# nothing Nadare writes or reads below the prefix may follow a link the game left there
# (the game search follows folder links on purpose, never a linked program: see _find_named).


def _plain_dirs(root: Path, parts: tuple[str, ...] | list[str]) -> Path:
    """``root/parts...`` made as real folders; a link (or file) on the way is refused."""
    here = Path(root)
    for part in parts:
        here = here / part
        if here.is_symlink():
            raise HostError(f"{here} is a link; refusing to use it")
        try:
            here.mkdir(exist_ok=True)
        except FileExistsError:
            raise HostError(f"{here} is not a folder") from None
        if not here.is_dir():
            raise HostError(f"{here} is not a folder")
    return here


def _below(root: Path, path: Path) -> tuple[str, ...]:
    try:
        return Path(path).relative_to(root).parts
    except ValueError:
        raise HostError(f"{path} is not inside {root}") from None


def _write_plain(path: Path, data: bytes, mode: int) -> None:
    """Replace ``path`` with a new regular file; a link there is replaced, never followed.

    The old file stays until the new one is whole: a sign-in cut short by a full disk would
    otherwise count as the newest one.
    """
    if path.is_dir() and not path.is_symlink():
        raise HostError(f"{path} is a folder")
    atomicfile.write(path, data, mode=mode)


def _keep_mtime(source: Path, target: Path) -> None:
    """Carry the source's times over (the newer sign-in wins by mtime), not its mode."""
    info = source.stat(follow_symlinks=False)
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)


def _read_plain(path: Path) -> bytes:
    """The bytes of a regular file at ``path``; a link raises ``OSError`` (ELOOP)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a pipe never blocks
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        return handle.read()


# ----------------------------------------------------------------- pinned hosts


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def stage_hosts(prefix: str | Path) -> Path:
    """Copy both pinned helpers into the prefix; return their folder there.

    A helper that is missing or does not match its pin is refused rather than
    run: these are the only Nadare binaries that touch the game's session.
    """
    folder = _plain_dirs(Path(prefix), STAGE_PARTS)
    os.chmod(folder, 0o700)
    for source, name, want in (
        (INTL_HOST, INTL_HOST_NAME, INTL_HOST_SHA256),
        (SAIL_HOST, SAIL_HOST_NAME, SAIL_HOST_SHA256),
    ):
        data = source.read_bytes() if source.is_file() else b""
        if not data:
            raise HostError(f"the NIKKE helper {name} is missing; reinstall Nadare")
        if hashlib.sha256(data).hexdigest() != want:
            raise HostError(f"the NIKKE helper {name} does not match its pin; reinstall Nadare")
        _write_plain(folder / name, data, 0o700)
    return folder


# ---------------------------------------------------------------- INTL cache


def cache_storage_dir(
    prefix: str | Path, parent_name: str = PARENT_NAME, game_id: int = GAME_ID
) -> Path:
    """The INTL service's own storage folder inside a Wine prefix."""
    users = Path(prefix) / "drive_c" / "users"
    preferred = users / "steamuser"
    if preferred.is_dir():
        user = preferred
    else:
        try:
            user = next(
                p
                for p in sorted(users.iterdir())
                if p.is_dir() and not p.is_symlink() and p.name != "Public"
            )
        except (OSError, StopIteration):
            user = users / "steamuser"
    return user / "AppData" / "Roaming" / parent_name / str(game_id) / "intl_service"


def has_cache(cache_dir: str | Path) -> bool:
    """Whether ``cache_dir`` holds a saved INTL sign-in."""
    cache = Path(cache_dir)
    auth = cache / "intl_auth.txt"
    try:
        # An empty file is what a killed or failed sign-in leaves: not a sign-in.
        return auth.is_file() and auth.stat().st_size > 0 and (
            cache / "mmkv" / "mmkv.default"
        ).is_file()
    except OSError:
        return False


def save_cache(source: str | Path, cache_dir: str | Path) -> None:
    """Copy the service cache into Nadare's profile (directory 0700, files 0600)."""
    src = Path(source)
    auth = src / "intl_auth.txt"
    if auth.is_symlink() or not auth.is_file():
        raise HostError(f"no intl_auth.txt in {src}")
    found: list[tuple[str, bytes]] = []
    for rel in CACHE_FILES:
        source_file = src / rel
        required = rel in _REQUIRED_CACHE_FILES
        # A link anywhere on the way (a linked mmkv folder, say) would copy a file from outside
        # the prefix into Nadare's cache and later back into the prefix (final round).
        on_the_way = [src.joinpath(*Path(rel).parts[:i]) for i in range(1, len(Path(rel).parts))]
        if any(folder.is_symlink() for folder in on_the_way) or (
            source_file.is_symlink() or not source_file.is_file()
        ):
            if required:  # a link the game left could point at any file in home
                raise HostError(f"{source_file} is missing or is a link")
            continue
        try:
            data = _read_plain(source_file)
        except OSError as exc:
            if required:
                raise HostError(f"cannot read {source_file}: {exc}") from exc
            continue
        found.append((rel, data))
    dst = Path(cache_dir)
    dst.mkdir(parents=True, exist_ok=True)
    os.chmod(dst, 0o700)
    # The sign-in itself goes last: its time says which copy is newer, so a save cut off before
    # it is done again.
    for rel, data in sorted(found, key=lambda item: item[0] in _REQUIRED_CACHE_FILES):
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_plain(target, data, 0o600)
        _keep_mtime(src / rel, target)


def restore_cache(
    cache_dir: str | Path, destination: str | Path, *, root: str | Path | None = None
) -> None:
    """Put a saved INTL sign-in back into the prefix (files 0600).

    With ``root`` (the prefix), every folder from ``root`` down to each file is checked to be a
    real folder, and no file is written through a link.
    """
    src = Path(cache_dir)
    if not has_cache(src):
        raise HostError(f"no saved NIKKE sign-in in {src}")
    dst = Path(destination)
    if root is not None:
        dst = _plain_dirs(Path(root), _below(Path(root), dst))
    else:
        dst.mkdir(parents=True, exist_ok=True)
    for rel in CACHE_FILES:
        source_file = src / rel
        if source_file.is_symlink() or not source_file.is_file():
            continue  # a link in the cache is never followed into the prefix (#1207 b029)
        try:
            data = _read_plain(source_file)
        except OSError:
            continue
        target_dir = _plain_dirs(dst, Path(rel).parent.parts)
        target = target_dir / Path(rel).name
        _write_plain(target, data, 0o600)
        _keep_mtime(source_file, target)


# ------------------------------------------------------------ game-auth blob
# #1420: the INTL service runs in a runner of its own (umu, Proton, Wine, then a Chromium app)
# only to return the game-auth blob: ~7 s of every Play. The blob says when it expires, so it is
# kept next to the saved sign-in (same folder, same 0600 rules) and reused while it is good. It
# never goes into the prefix: restore_cache copies CACHE_FILES only.

GAME_AUTH_NAME = "game-auth.json"
#: A blob this close to its expiry is not reused (a session may last hours).
GAME_AUTH_MARGIN_SECONDS = 86_400


def auth_fingerprint(cache_dir: str | Path) -> str | None:
    """A digest of the saved sign-in (``intl_auth.txt``); ``None`` without one or via a link."""
    try:
        data = _read_plain(Path(cache_dir) / "intl_auth.txt")
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest() if data else None


def _expiry(auth: dict[str, Any]) -> int | None:
    value = auth.get("token_expire_time")
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value.strip())
    return value if isinstance(value, int) and value > 0 else None


def _usable_auth(auth: Any) -> bool:
    return (
        isinstance(auth, dict)
        and all(isinstance(auth.get(k), str) and auth.get(k) for k in REQUIRED_AUTH_FIELDS)
        and _expiry(auth) is not None
    )


def save_game_auth(cache_dir: str | Path, auth: dict[str, Any], fingerprint: str | None) -> bool:
    """Keep ``auth`` for the sign-in ``fingerprint``; ``False`` (nothing kept) when it is unfit.

    A blob without a readable expiry is not kept: Nadare cannot tell when it goes stale.
    """
    folder = Path(cache_dir)
    if not fingerprint or not _usable_auth(auth) or folder.is_symlink() or not folder.is_dir():
        return False
    doc = {"fingerprint": fingerprint, "auth": auth}
    _write_plain(folder / GAME_AUTH_NAME, json.dumps(doc, ensure_ascii=False).encode(), 0o600)
    return True


def load_game_auth(
    cache_dir: str | Path, fingerprint: str | None, *, now: float | None = None
) -> dict[str, Any] | None:
    """The kept blob when it belongs to ``fingerprint`` and is not about to expire."""
    if not fingerprint:
        return None
    try:
        doc = json.loads(_read_plain(Path(cache_dir) / GAME_AUTH_NAME).decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("fingerprint") != fingerprint:
        return None
    auth = doc.get("auth")
    if not _usable_auth(auth):
        return None
    current = time.time() if now is None else now
    if _expiry(auth) <= current + GAME_AUTH_MARGIN_SECONDS:
        return None
    return auth


def drop_game_auth(cache_dir: str | Path) -> None:
    """Forget the kept blob (a link there is removed, never followed)."""
    with contextlib.suppress(OSError):
        (Path(cache_dir) / GAME_AUTH_NAME).unlink()


# ------------------------------------------------------------- command lines


def windows_command_line(args: list[str]) -> str:
    """Quote arguments for CreateProcessW using the Windows C runtime rules."""
    return subprocess.list2cmdline(args)


def intl_command(
    host: str,
    service: str,
    out: str,
    *,
    parent_name: str = PARENT_NAME,
    game_id: int = GAME_ID,
    login_channel: int = LOGIN_CHANNEL,
    auto_login: int = 1,
    rsp_timeout_ms: int | None = None,
) -> list[str]:
    """Arguments for the INTL service host (``--out`` is a Windows path)."""
    command = [
        host,
        "--service",
        service,
        "--out",
        out,
        "--parent-name",
        parent_name,
        "--game-id",
        str(game_id),
        "--login-channel",
        str(login_channel),
        "--auto-login",
        str(auto_login),
    ]
    if rsp_timeout_ms is not None:
        command.extend(["--rsp-timeout-ms", str(rsp_timeout_ms)])
    return command


def sail_command(
    host: str,
    session: str,
    game_exe: str,
    game_cwd: str,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Arguments for the Sail host (all paths are Windows paths)."""
    return [host, session, "--launch", game_exe, game_cwd, *(extra_args or [])]


def host_env(
    prefix: str | Path,
    *,
    launcher_dir: str,
    log: str | None = None,
    base: dict[str, str] | None = None,
) -> dict[str, str]:
    """Environment only the Sail host needs; the runner supplies the rest."""
    env = dict(base if base is not None else os.environ)
    env["WINEPREFIX"] = str(prefix)
    env["SAIL_LAUNCHER_DIR"] = launcher_dir
    if log:
        env["SAIL_HOST_LOG"] = log
    return env


# --------------------------------------------------------------- session work


def read_auth(path: str | Path) -> dict[str, Any]:
    """Read the ``session.enc.json`` the INTL host wrote."""
    try:
        auth = json.loads(_read_plain(Path(path)).decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise HostError(f"the NIKKE sign-in returned no session: {exc}") from exc
    if not isinstance(auth, dict):
        raise HostError("the NIKKE sign-in returned an unexpected session")
    return auth


def make_session_file(
    auth: dict[str, Any], path: str | Path, *, game_resource_path: str
) -> Path:
    """Write the Sail session JSON with 0600 permissions and return it."""
    target = Path(path)
    session = build_session(auth, game_resource_path=game_resource_path)
    # Never through a link planted at the target (#1207 b028).
    _write_plain(target, json.dumps(session, ensure_ascii=False).encode("utf-8"), 0o600)
    return target


def private_workdir(parent: str | Path) -> Path:
    """A fresh 0700 directory for one run's session files.

    A run removes its own folder when it ends, but a hard kill or power loss leaves it, with a
    live session inside: the next run (the profile lock keeps runs one at a time) clears every
    such folder first (#1231). Links are removed, never followed.
    """
    folder = Path(parent)
    try:
        children = list(folder.iterdir())
    except OSError:
        children = []
    for child in children:
        if not child.name.startswith("session-"):
            continue
        try:
            if stat.S_ISDIR(child.lstat().st_mode):
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()
        except OSError:
            pass
    return Path(tempfile.mkdtemp(prefix="session-", dir=str(folder)))
