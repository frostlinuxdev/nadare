# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Generic Wine/Proton backend.

Adapted from the stella-launcher-client ``launcher.py`` runner discovery and
launch-mode table, trimmed to the GameBackend contract: build the command,
fork it with output streamed as Events, detect and stop a running game.

Profile keys (top level or under ``extra``):

``install_dir`` / ``exe_name`` (or ``launch_exe``)
    the Windows executable to fork.
``prefix`` / ``wineprefix``
    ``WINEPREFIX`` (defaults to the profile data dir's ``prefix``).
``proton_runner`` (or ``runner``)
    a Steam Linux Runtime Proton runner directory; when set the game runs
    through ``umu-run`` with ``PROTONPATH`` instead of a bare Wine.
``wine_binary``
    Wine executable. When empty, the game runs on the default Proton runner.
``umu_binary``
    ``umu-run`` (default).
``launch_args``
    extra argv / a shell-word string appended after the executable.
``extra_env``
    mapping of extra environment variables.
``process_match``
    extra substring used to detect/stop the running game.

The process helpers here (``stream``/``scan_pids``/``stop_pids``) are shared
with the other generic backends, which use the same subprocess machinery.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core import (
    download,
    gamelogs,
    graphics,
    graphicsapi,
    launchargs,
    legacywine,
    mangohud,
    monitors,
    operation_policy,
    paths,
    prefixguard,
    process,
    protoncmd,
    runlock,
    runners,
    storage,
    vcredist,
)
from ..core import sandbox as sandbox  # noqa: F401 - tests patch sandbox through this module
from ..core.backends import (
    LAUNCH_PREFIX,
    PREFIX_HELP,
    BackendError,
    GameBackend,
    Option,
    Status,
    wine_prefix,
)
from ..core.config import as_bool, profile_value
from ..core.events import Cancel, Cancelled, Event, mask
from ..core.prefixtools import PrefixToolsMixin
from ..core.sandboxed import SANDBOX_EXEMPTION_OPTIONS, SandboxMixin

log = logging.getLogger("nadare.backends.wine")

_SIGNAL_TERM = 15


# --------------------------------------------------------------------------
# shared helpers (imported by steam.py)
# --------------------------------------------------------------------------
def profile_setting(profile: dict[str, Any], key: str, default: Any = None) -> Any:
    """Read a profile key from the top level or from its ``extra`` mapping."""
    return profile_value(profile, key, default)


def path_option(value: Any, base: Path | None = None) -> Path | None:
    raw = str(value).strip() if value not in (None, "") else ""
    if not raw:
        return None
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute() and base is not None:
        path = Path(base) / path
    return path


def _wineserver_for(argv: Iterable[str], env: dict[str, str]) -> tuple[Path, Path | None] | None:
    """Return ``(wineserver, prefix)`` for the Wine/Proton runner, if known.

    For a Proton runner (``PROTONPATH`` set) the wineserver lives inside the
    runner tree; for bare Wine it sits next to the wine binary. Only the runner
    that was actually started is used, never an unrelated wineserver on PATH.
    """
    cmd = [str(a) for a in argv]
    if not cmd:
        return None
    env = env or {}
    proton = env.get("PROTONPATH")
    if proton:
        wineserver = Path(proton) / "files" / "bin" / "wineserver"
    else:
        wineserver = Path(cmd[0]).parent / "wineserver"
    # umu uses an explicitly-set WINEPREFIX as the Wine prefix (and mirrors it
    # into STEAM_COMPAT_DATA_PATH), so prefer that when present.
    prefix_raw = env.get("WINEPREFIX") or env.get("STEAM_COMPAT_DATA_PATH")
    prefix = Path(prefix_raw) if prefix_raw else None
    return wineserver, prefix


#: A cancelled launch and the Stop queued behind it would otherwise run the same
#: ``wineserver -k`` twice (2 x 15 s). An immediate repeat after a successful kill is skipped; a
#: failed kill, or a later Stop, retries.
_WINESERVER_KILLED: dict[str, float] = {}
_WINESERVER_KILL_COOLDOWN = 3.0


def _kill_key(prefix: Path) -> str:
    """The prefix's real location, so one wineserver is one entry however it was spelled."""
    try:
        return os.path.realpath(str(prefix))
    except (OSError, ValueError):
        return os.path.normpath(str(prefix))


def _forget_kill(argv: Iterable[str], env: dict[str, str]) -> None:
    """A new process run means a new wineserver: an earlier kill record is about an old one."""
    found = _wineserver_for(argv, env)
    if found is not None and found[1] is not None:
        _WINESERVER_KILLED.pop(_kill_key(found[1]), None)


def _stop_wineserver(argv: Iterable[str], env: dict[str, str]) -> None:
    """Best-effort ``wineserver -k`` for the runner behind ``argv``.

    Called only after a cancelled operation; a normal child exit leaves the
    wineserver alone. A missing wineserver is a no-op (never falls back to an
    unrelated ``wineserver`` on PATH).
    """
    found = _wineserver_for(argv, env)
    if found is None:
        return
    wineserver, prefix = found
    if prefix is None:
        return  # no owned prefix: never kill the ambient/default wineserver
    if not wineserver.is_file():
        return
    key = _kill_key(prefix)
    now = time.monotonic()
    if now - _WINESERVER_KILLED.get(key, -_WINESERVER_KILL_COOLDOWN) < _WINESERVER_KILL_COOLDOWN:
        return
    child_env = dict(env)
    child_env["WINEPREFIX"] = str(prefix)
    try:
        subprocess.run(
            [str(wineserver), "-k"],
            env=child_env,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return  # it may still be alive: a retry must not be skipped
    _WINESERVER_KILLED[key] = time.monotonic()


def stop_runner_wineserver(
    *, prefix: Path, proton: str | None = None, wine_binary: Path | None = None
) -> None:
    """Best-effort ``wineserver -k`` for the runner a profile actually uses.

    Resolves the wineserver the same way a launch does (runner-local for
    Proton, next to the wine binary for bare Wine) instead of the first
    ``wineserver`` on ``PATH``. Uses Nadare's pinned XDG environment so it
    never touches the host's real ``~/.local``.
    """
    env = process.build_env(None, extra={"WINEPREFIX": str(prefix)})
    if proton:
        env["PROTONPATH"] = str(proton)
        argv = [str(proton)]
    elif wine_binary is not None:
        argv = [str(wine_binary)]
    else:
        try:
            argv = [str(first_wine())]
        except BackendError:
            return
    _stop_wineserver(argv, env)


#: The other window first asks the game to close, then sweeps its processes for up to 10 s, and
#: only then lets go of the run lock.
STOP_ELSEWHERE_SECONDS = 35.0


def stop_elsewhere(
    prefix: Path,
    info: Callable[[str], object],
    *,
    timeout: float | None = None,
    poll: float = 0.2,
) -> bool | None:
    """Ask the Nadare window that started the game in ``prefix`` to stop it, and wait.

    In the Flatpak every window has its own process namespace, so the game's processes are not
    visible here; the run lock (:mod:`nadare.core.runlock`) carries the request. One helper for
    every Wine backend (#1455 R4-2). Raises when the game is still running at the end, so no
    caller can report it as stopped (#2588)."""
    if timeout is None:
        timeout = STOP_ELSEWHERE_SECONDS
    info("asking the other Nadare window to stop the game")
    request = runlock.request_stop(prefix)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and runlock.running(prefix):
        time.sleep(poll)
    if runlock.running(prefix):
        info(f"the game did not stop within {timeout:g} s")
        raise BackendError(
            "The game is still running in another Nadare window. Close it there, then try again."
        )
    return runlock.stop_reply(prefix, request)


@contextlib.contextmanager
def run_lock(ctx: Any, prefix: Path, on_stop: Callable[[], object]) -> Iterator[None]:
    """Hold what a running game holds, and start only when no operation has its files.

    Inside the Flatpak the run lock lets other Nadare windows see this launch and ask it to
    stop. The operation check comes after it: Play may have waited since its first check, and
    an operation looks for the run lock once it has its own (#2589)."""
    held = (
        runlock.guard(prefix, on_stop, cancel=ctx.cancel)
        if sandbox.in_flatpak()
        else contextlib.nullcontext()
    )
    with held:
        operation_policy.refuse_launch_during_operation(ctx.name)
        ctx.holds_run_lock = True
        try:
            yield
        finally:
            ctx.holds_run_lock = False


def running_elsewhere(ctx: Any, prefix: Path) -> bool:
    """Another Flatpak window launched the game in ``prefix``.

    Neither the launch that asks nor the one that started this process counts: a Stop that
    asked its own launch would wait for a lock only that launch can release (#2102, #2588)."""
    return (
        sandbox.in_flatpak()
        and not getattr(ctx, "holds_run_lock", False)
        and not runlock.held_by_parent(prefix)
        and runlock.running(prefix)
    )


def launch_options(profile: dict[str, Any]) -> dict[str, str]:
    """Only Play passes a prefix to stream. Stop still needs the original runner argv."""
    raw = profile_setting(profile, "launch_prefix")
    return {"launch_prefix": raw} if isinstance(raw, str) and raw.strip() else {}


def wrap_launch(argv: list[str], env: dict[str, str], launch_prefix: str = "") -> list[str]:
    """Wrap the finished game command, including the Sandbox, without invoking a shell."""
    if not launch_prefix:
        return argv
    try:
        parts = shlex.split(launch_prefix)
    except ValueError as exc:
        raise BackendError("Check the quotes in Launch command prefix.") from exc
    if parts.count("%command%") > 1:
        raise BackendError("Use %command% only once in Launch command prefix.")
    at = parts.index("%command%") if "%command%" in parts else len(parts)
    executable = shutil.which(parts[0], path=env.get("PATH")) if at else None
    if at and not executable:
        where = " inside Flatpak" if sandbox.in_flatpak() else ""
        raise BackendError(
            f"Launch command ‘{parts[0]}’ was not found{where}. "
            "Check or clear Launch command prefix in Settings."
        )
    if executable and not os.path.isabs(executable):
        # Some launchers change cwd to the game directory after this check.
        parts[0] = os.path.abspath(executable)
    return [*parts[:at], *argv, *parts[at + 1 :]]


def stream(
    argv: Iterable[str],
    env: dict[str, str],
    on_line: Callable[[str], None] | None = None,
    cancel: Cancel | None = None,
    stop_wine: bool = True,
    cwd: str | os.PathLike[str] | None = None,
    before_stop: Callable[[], object] | None = None,
    launch_prefix: str = "",
) -> int:
    """Run ``argv`` in its own process group, streaming merged output.

    Cancellation is checked at least every 0.2 s regardless of output, the
    whole process group is signalled, and the call returns as soon as the
    direct child exits even if a grandchild (wineserver) holds the stdout pipe.
    ``before_stop`` runs once before that signal (Stop asks the game to close).
    """
    cmd = [str(part) for part in argv]
    emit = None
    if on_line is not None:

        def emit(event: Event) -> None:
            if event.kind == "log":
                on_line(event.message)

    runner = cmd
    cmd = wrap_launch(runner, env, launch_prefix)
    _forget_kill(runner, env)
    try:
        completed = process.run(
            cmd,
            env=env,
            emit=emit,
            cancel=cancel,
            errors="replace",
            cwd=cwd,
            before_stop=before_stop,
        )
    except Cancelled:
        if stop_wine:
            _stop_wineserver(runner, env)
        raise
    except OSError as exc:
        raise BackendError(f"could not start {cmd[0]}: {exc}") from exc
    return completed.returncode


@dataclass(frozen=True)
class ProcessQuery:
    """A structured process match.

    Only a process that actually belongs to the game is counted:

    * its ``WINEPREFIX`` / ``STEAM_COMPAT_DATA_PATH`` equals :attr:`prefix`
      (the Wine/Proton/umu process tree), or
    * it has *no* Wine prefix environment and its ``argv[0]`` basename matches
      one of :attr:`names` (the game or launcher executable, e.g. ``game.exe``
      started directly); with :attr:`exe_path` it must also run in this game's
      prefix or be that very file, or
    * one of its argv elements equals one of :attr:`args` exactly (a resolved
      script path, a ``steam://rungameid/<id>`` token).

    Matching a bare substring of a path is *never* enough: a shell, editor or
    file manager that merely mentions the prefix must not read as "running".
    A process in a *different* Wine prefix is never counted, even when its exe
    name coincides. ``match`` is an explicit user override: outside
    :attr:`require_name` it is a substring of the full command line; with
    :attr:`require_name` it must be inside the prefix and appears in ``argv[0]``
    only, so a stub that merely mentions the game in its arguments is not it.
    """

    prefix: str = ""
    names: tuple[str, ...] = ()
    match: str = ""
    args: tuple[str, ...] = ()
    #: Require the executable name as well as prefix ownership (launcher games).
    require_name: bool = False
    #: With :attr:`require_name`: executables that are never the game, not even through
    #: :attr:`match` (the launcher and its windowless helpers, #1852).
    not_names: tuple[str, ...] = ()
    #: An AppImage's path: a process belongs when its ``APPIMAGE`` environment names it. The
    #: AppImage runtime sets that for the program it starts, so a second copy of the same
    #: game elsewhere on disk is never counted (osu!, #2127).
    appimage: str = ""
    #: With :attr:`appimage`: the program the AppImage starts. Only it counts through
    #: ``APPIMAGE``; a browser the game opens inherits that variable and is not the game.
    appimage_inner: str = ""
    #: The full path of the configured executable. A process without a Wine prefix in its
    #: environment then counts by name only in Wine's default prefix; elsewhere it must be this
    #: file, so another program with the same file name is never stopped.
    exe_path: str = ""
    _extra: tuple[str, ...] = field(default=(), repr=False)


def cmdline_argv(entry: Path) -> list[str] | None:
    """Split ``/proc/<pid>/cmdline`` into argv, or ``None`` when unreadable."""
    try:
        raw = (entry / "cmdline").read_bytes()
    except OSError:
        return None
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _environ_map(entry: Path) -> dict[str, str]:
    """Parse ``/proc/<pid>/environ`` into a mapping (best effort)."""
    try:
        raw = (entry / "environ").read_bytes()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for chunk in raw.split(b"\0"):
        if not chunk:
            continue
        key, _, value = chunk.partition(b"=")
        out[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return out


def _cwd_of(entry: Path) -> str:
    """The working directory of ``/proc/<pid>``, or ``""`` when it cannot be read."""
    try:
        return os.readlink(entry / "cwd")
    except OSError:
        return ""


def environ_of(pid: int, *, proc_root: str | os.PathLike[str] = "/proc") -> dict[str, str]:
    """The environment ``pid`` was started with, or ``{}`` when it cannot be read."""
    return _environ_map(Path(proc_root) / str(pid))


def _same_path(first: str | None, second: str | None) -> bool:
    if not first or not second:
        return False
    if os.path.normpath(first) == os.path.normpath(second):
        return True
    # A game in the Flatpak Sandbox is told the real path of a symlinked game folder
    # (~/Games -> another drive), while the profile names the symlink.
    return os.path.realpath(first) == os.path.realpath(second)


def _is_prefix(value: str, prefix: str) -> bool:
    """``value`` is the prefix itself or the ``pfx`` folder Proton keeps inside it."""
    return _same_path(value, prefix) or _same_path(value, os.path.join(prefix, "pfx"))


def _executable_path(argv: list[str]) -> str:
    """``argv[0]`` lowercased, cut after its first ``.exe``.

    Wine can show a whole Windows command line as one ``argv[0]``; the arguments after
    the executable must not match a ``process_match`` rule.
    """
    first = argv[0].lower() if argv else ""
    end = first.find(".exe")
    return first if end < 0 else first[: end + 4]


def _appimage_argv_target(argv: list[str]) -> tuple[str, list[str]]:
    """Return ``(executable, remaining_args)`` for direct or ``flatpak-spawn --host`` (#2127)."""
    if not argv:
        return "", []
    if os.path.basename(argv[0]) == "flatpak-spawn":
        host = False
        idx = 1
        while idx < len(argv):
            part = argv[idx]
            if part == "--":
                idx += 1
                break
            if part == "--host":
                host = True
                idx += 1
                continue
            if part.startswith("-"):
                idx += 1
                continue
            break
        if host and idx < len(argv):
            return argv[idx], argv[idx + 1 :]
        return "", []
    return argv[0], argv[1:]


#: Public names for the osu! backend, which matches host processes by the same rules (#2127).
appimage_argv_target = _appimage_argv_target
same_path = _same_path


def _runs_configured_exe(query: ProcessQuery, argv: list[str], cwd: str) -> bool:
    """Whether a process that names no Wine prefix runs ``query.exe_path``'s game.

    Without ``WINEPREFIX`` Wine uses ``~/.wine``, so a name is enough only for a game set up
    there. Nadare's own launches always name the prefix; this is for one started by hand.
    """
    length = len(_executable_path(argv))
    shown = argv[0][:length].replace("\\", "/") if argv else ""
    if shown.rsplit("/", 1)[-1].lower() not in {name.lower() for name in query.names if name}:
        return False
    default = os.path.expanduser("~/.wine")
    if query.prefix and _is_prefix(default, str(query.prefix)):
        return True
    if re.match(r"[A-Za-z]:/", shown):
        drive, rest = shown[0].lower(), shown[3:]
        root = {"z": "/", "c": os.path.join(default, "drive_c")}.get(
            drive, os.path.join(default, "dosdevices", f"{drive}:")
        )
        shown = os.path.join(root, rest.lstrip("/"))
    elif not shown.startswith("/"):
        if not cwd:
            return False
        shown = os.path.join(cwd, shown)
    wanted = {os.path.normpath(query.exe_path).lower(), os.path.realpath(query.exe_path).lower()}
    return bool(
        wanted & {os.path.normpath(shown).lower(), os.path.realpath(shown).lower()}
    )


def _query_matches(
    query: ProcessQuery, argv: list[str], env: dict[str, str], cwd: str = ""
) -> bool:
    prefix = str(query.prefix).strip() if query.prefix else ""
    names = {name.lower() for name in query.names if name}
    extra = str(query.match).strip() if query.match else ""
    wanted_args = {arg for arg in query.args if arg}
    # Proton and umu run Wine in <prefix>/pfx and say so in WINEPREFIX, while
    # STEAM_COMPAT_DATA_PATH is the prefix itself: either one names the game's prefix.
    env_prefixes = [
        value for value in (env.get("WINEPREFIX"), env.get("STEAM_COMPAT_DATA_PATH")) if value
    ]
    if query.require_name:
        # Cut after ``.exe`` first: Wine can show ``Game.exe -arg`` (or a launcher command
        # line naming the game) as one ``argv[0]`` (#1852).
        basename = _executable_path(argv).replace("\\", "/").rsplit("/", 1)[-1]
        if basename in {name.lower() for name in query.not_names if name}:
            return False
        owned = not env_prefixes or any(_is_prefix(value, prefix) for value in env_prefixes)
        if not owned:
            return False
        if basename in names:
            return True
        # ``match`` stays the user's explicit override: a launcher ``exe_name`` that
        # spawns the game under another name is found through it (#1821). It is looser
        # than an exact name, so it needs the prefix in the environment (a host editor
        # or ``grep`` mentioning the game is not it), and only the executable itself
        # counts: a stub carrying the game path in argv[1..] is still the stub (NEON 9).
        if prefix and not env_prefixes:
            return False
        return bool(extra) and extra.lower() in _executable_path(argv)
    belongs = bool(prefix) and any(_is_prefix(value, prefix) for value in env_prefixes)
    if not belongs and query.appimage:
        target, rest = _appimage_argv_target(argv)
        if "--appimage-extract" not in rest:
            inner_ok = not query.appimage_inner or (
                os.path.basename(target) == query.appimage_inner
            )
            belongs = (inner_ok and _same_path(env.get("APPIMAGE"), query.appimage)) or _same_path(
                target, query.appimage
            )
    if not belongs and names and not env_prefixes:
        if query.exe_path:
            belongs = _runs_configured_exe(query, argv, cwd)
        else:
            belongs = os.path.basename(argv[0]).lower() in names
    if not belongs and wanted_args:
        belongs = any(arg in argv for arg in wanted_args)
    if not belongs and extra:
        belongs = extra in " ".join(argv)
    return belongs


def _own_pid() -> int:
    """This process's PID, which a scan never reports (tests point it away from fake PIDs)."""
    return os.getpid()


def _scan_query(query: ProcessQuery, *, proc_root: str | os.PathLike[str] = "/proc") -> list[int]:
    """Return PIDs that belong to ``query`` under ``proc_root``."""
    prefix = str(query.prefix).strip() if query.prefix else ""
    names = {name.lower() for name in query.names if name}
    extra = str(query.match).strip() if query.match else ""
    wanted_args = {arg for arg in query.args if arg}
    if not prefix and not names and not extra and not wanted_args and not query.appimage:
        return []
    me = _own_pid()
    uid = os.getuid()
    hits: list[int] = []
    proc = Path(proc_root)
    try:
        entries = list(proc.iterdir())
    except OSError:
        return hits
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            # Another user's environ is unreadable, which would make the
            # basename/argument branches match a process we cannot stop.
            if entry.stat().st_uid != uid:
                continue
        except OSError:
            continue
        argv = cmdline_argv(entry)
        if not argv:
            continue
        # The environment only matters to the prefix, AppImage and basename branches below.
        env = _environ_map(entry) if (prefix or names or query.appimage) else {}
        cwd = _cwd_of(entry) if query.exe_path else ""
        if _query_matches(query, argv, env, cwd):
            hits.append(pid)
    return hits


#: pid -> start time captured at scan, so ``stop_pids`` can tell a recycled PID.
_SCAN_START: dict[int, str | None] = {}


#: Status probes scan every few seconds; keep only the newest records.
_SCAN_START_MAX = 4096


def remember_start(pids: list[int]) -> list[int]:
    for pid in pids:
        _SCAN_START.pop(pid, None)  # re-insert: newest last
        _SCAN_START[pid] = process._pid_starttime(pid)
    while len(_SCAN_START) > _SCAN_START_MAX:
        del _SCAN_START[next(iter(_SCAN_START))]
    return pids


class GamePidsMixin:
    """``GameBackend.game_pids`` from the backend's own Stop rule (#1654)."""

    def game_pids(self) -> Callable[[], list[int]] | None:
        return game_pids(self)

    def game_processes(self) -> Callable[[], bool] | None:
        return game_processes(self)


def game_pids(backend) -> Callable[[], list[int]] | None:
    """The pids Stop would treat as ``backend``'s game, as a callable for the launch monitor.

    ``None`` when the backend has no reliable process rule; never raises.
    """
    try:
        patterns = getattr(backend, "_patterns", None)
        if callable(patterns):
            query = patterns()
        elif callable(getattr(backend, "prefix", None)):
            query = ProcessQuery(prefix=str(backend.prefix()))
        else:
            query = None
    except Exception:  # noqa: BLE001 - no ownership rule is not a launch failure
        query = None
    if query is None:
        return None
    return lambda: scan_pids(query)


def game_processes(backend) -> Callable[[], bool] | None:
    """A callable saying whether ``backend``'s game itself is running (#1821).

    ``game_process_names`` names the game where the backend knows it (a publisher
    launcher runs before it). Where that is empty, the backend's own process rule is
    narrowed to the names it adds beyond its launcher and any windowless helper, then
    required by name so a prefix-wide Stop rule does not count the launcher or its
    webview helpers. The prefix and the user's ``process_match`` come from that same
    rule: ``WineBackend`` has ``_prefix()``, not ``prefix()``, and a launcher
    ``exe_name`` needs ``process_match`` to follow the game it spawns. When the backend
    does not name its game and ``process_match`` is set, only ``process_match`` opens
    the gate (the started exe may be the stub), never on a launcher or helper exe.
    ``None`` when no narrower rule exists; never raises.
    """
    try:
        patterns = getattr(backend, "_patterns", None)
        query = patterns() if callable(patterns) else None
        names = tuple(getattr(backend, "game_process_names", ()) or ())
        first_frame = tuple(getattr(backend, "first_frame_process_names", ()) or ())
        profile = getattr(getattr(backend, "ctx", None), "profile", None)
        if first_frame and not (
            isinstance(profile, dict)
            and (profile_setting(profile, "exe_name") or profile_setting(profile, "launch_exe"))
        ):
            # The gate follows the exe Nadare starts; an override replaces the known game exe.
            names = first_frame
        launcher = getattr(backend, "_launcher_query", None)
        launcher_names = set()
        if callable(launcher):
            launcher_names = {name.lower() for name in getattr(launcher(), "names", ()) if name}
        excluded = {
            name.lower() for name in getattr(backend, "game_process_exclude", ()) or () if name
        }
        # Both come from the rule itself: ``WineBackend`` has ``_prefix()``, not ``prefix()``.
        prefix = str(getattr(query, "prefix", "") or "")
        match = str(getattr(query, "match", "") or "").strip()
        if not names:
            if match:
                # The backend does not name its game, so the exe Nadare starts may be a
                # stub; the user's ``process_match`` names the game instead (#1852).
                names = ()
            else:
                names = tuple(
                    name
                    for name in getattr(query, "names", ())
                    if name and name.lower() not in launcher_names and name.lower() not in excluded
                )
                if not names:
                    return None
        game = ProcessQuery(
            prefix=prefix,
            names=names,
            match=match,
            require_name=True,
            # A ``match`` hit on the launcher's own folder is still the launcher (#1852).
            not_names=tuple(sorted((launcher_names | excluded) - {n.lower() for n in names})),
        )
    except Exception:  # noqa: BLE001 - no ownership rule is not a launch failure
        return None
    return lambda: bool(scan_pids(game))


def scan_pids(
    patterns: ProcessQuery | Iterable[str],
    names: Iterable[str] | None = None,
    *,
    proc_root: str | os.PathLike[str] = "/proc",
    process_match: str = "",
) -> list[int]:
    """PIDs matching a :class:`ProcessQuery` (or legacy substring patterns).

    Accepts either a structured :class:`ProcessQuery`, a ``(prefix, names)``
    pair, or the older iterable of substring patterns.  The legacy iterable
    branch keeps the generic backends (Steam app id, script name) working
    unchanged; the Wine/Proton backends pass a structured query so they never
    match a bare path.
    """
    if isinstance(patterns, ProcessQuery):
        round_ = process.current_process_scan_round()
        if round_ is not None and Path(proc_root) == round_.proc_root:
            hits: list[int] = []
            for record in round_.records():
                cwd = _cwd_of(round_.proc_root / str(record.pid)) if patterns.exe_path else ""
                if _query_matches(patterns, record.argv, record.environ, cwd):
                    _SCAN_START[record.pid] = record.started
                    hits.append(record.pid)
            return hits
        return remember_start(_scan_query(patterns, proc_root=proc_root))
    if names is not None:
        query = ProcessQuery(
            prefix=str(patterns), names=tuple(str(n) for n in names), match=process_match
        )
        return remember_start(_scan_query(query, proc_root=proc_root))
    wanted = [p for p in patterns if p]
    if not wanted:
        return []
    me = _own_pid()
    hits: list[int] = []
    proc = Path(proc_root)
    try:
        entries = list(proc.iterdir())
    except OSError:
        return hits
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        cmd = raw.replace(b"\0", b" ").decode("utf-8", "replace")
        if any(pattern in cmd for pattern in wanted):
            hits.append(pid)
    return remember_start(hits)


_BROWSER_HELPERS = (
    "EpicWebHelper.exe", "UnrealCEFSubProcess.exe",
    "CefSharp.BrowserSubprocess.exe", "QtWebEngineProcess.exe",
)


def end_browser_helpers(query: ProcessQuery) -> list[str]:
    """End only named helpers with positive prefix and process identity (#2474)."""
    if not query.prefix or not query.names:
        return []
    records = process.ProcessScanRound().records()
    if any(
        _query_matches(query, r.argv, r.environ, _cwd_of(Path("/proc") / str(r.pid)))
        for r in records
    ):
        return []  # the game restarted during the grace period
    ended = []
    names = {name.lower(): name for name in _BROWSER_HELPERS}
    for record in records:
        name = names.get(_executable_path(record.argv).replace("\\", "/").rsplit("/", 1)[-1])
        if not name or record.started is None:
            continue
        prefix = record.environ.get("WINEPREFIX") or record.environ.get("STEAM_COMPAT_DATA_PATH")
        if not prefix or not _is_prefix(prefix, query.prefix):
            continue
        if process._pid_starttime(record.pid) != record.started:
            continue
        try:
            os.kill(record.pid, _SIGNAL_TERM)
        except OSError:
            continue
        ended.append(f"{name} (PID {record.pid})")
    return ended


def stop_pids(pids: Iterable[int], signal_: int = _SIGNAL_TERM) -> None:
    """Signal ``pids`` that are still the processes a scan saw.

    A PID whose start time was not recorded (it was unreadable at the scan, usually because the
    process had just ended) is never signalled: its number may belong to anything by now. The
    record is kept, so a second Stop checks again instead of signalling blind.
    """
    for pid in pids:
        started = _SCAN_START.get(pid)
        if started is None or process._pid_starttime(pid) != started:
            continue  # gone, recycled onto an unrelated process, or never identified
        try:
            os.kill(pid, signal_)
        except OSError:
            continue


def sweep_pids(
    pids: list[int],
    scan: Callable[[], list[int]],
    stop: Callable[..., None] | None = None,
) -> None:
    """Stop ``pids``; inside the Flatpak, look again until no process of the game is left.

    A Sandboxed game's Wine helpers can outlive the first signal (measured: a winedevice.exe
    that ignored SIGTERM and kept the launching Flatpak instance alive), and the app's
    ``wineserver -k`` cannot reach the Sandbox's wineserver.
    """
    stop = stop or stop_pids
    stop(pids)
    if not sandbox.in_flatpak():
        return
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        time.sleep(0.5)
        pids = scan()
        if not pids:
            return
        stop(pids, signal.SIGKILL)


def first_wine() -> Path:
    """The first plain Wine found, for callers that still need one."""
    found = legacywine.find_plain_wine()
    if found is not None:
        return found
    # Keep the module-level lookup hook for callers that patch it in tests.
    found = shutil.which("wine")
    if found:
        return Path(found)
    raise BackendError("wine not found on PATH (set wine_binary in the profile)")


# --------------------------------------------------------------------------
class WineBackend(GamePidsMixin, SandboxMixin, PrefixToolsMixin, GameBackend):
    kind = "wine"
    supports_update = False  # the game or its own launcher updates itself
    supports_secure_mode = True
    sandbox_default_on = False
    uses_wine_prefix = True

    options = (
        Option("install_dir", "Game folder", "path_dir", "Where the game lives."),
        Option(
            "exe_name",
            "Executable",
            "text",
            "Windows executable, relative to the game folder.",
        ),
        Option("prefix", "Wine prefix", "path_dir", PREFIX_HELP),
        Option("runner", "Runner", "runner", "Proton build/tag; empty uses the default Proton."),
        Option(
            "renderer",
            "Renderer",
            "choice",
            graphics.RENDERER_HELP,
            default="auto",
            choices=graphics.RENDERER_CHOICES,
        ),
        Option("launch_args", "Launch arguments", "args", "Extra arguments after the executable."),
        LAUNCH_PREFIX,
        Option(
            "secure_mode",
            "Sandbox",
            "bool",
            "Hides your home folder from the game (needs bubblewrap). The game can still use "
            "the network. Off by default for a game you added yourself: turn it on if the "
            "game needs nothing outside its folder. See docs/SECURE-MODE.md.",
            default=False,
        ),
        Option(
            "wine_binary",
            "Wine binary",
            "path_file",
            "A custom Wine executable; empty uses the default Proton.",
            advanced=True,
        ),
        Option(
            "umu_binary",
            "umu-run binary",
            "path_file",
            "umu-run executable used with a Proton runner.",
            advanced=True,
        ),
        Option(
            "extra_env",
            "Environment",
            "env",
            "One KEY=VALUE per line.",
            advanced=True,
        ),
        monitors.OPTION,
        mangohud.OPTION,
        Option(
            "process_match",
            "Process match",
            "text",
            "Extra substring used to detect the running game.",
            advanced=True,
        ),
        Option(
            "vcredist",
            "Visual C++ runtime",
            "bool",
            "Install the Microsoft Visual C++ runtime into the prefix (recommended; "
            "fixes stutter in some games). Off by default for an existing prefix; "
            "this backend never creates a prefix.",
            default=False,
        ),
        *SANDBOX_EXEMPTION_OPTIONS,
    )

    # ---- profile resolution -----------------------------------------------
    def _install_dir(self) -> Path:
        configured = path_option(profile_setting(self.ctx.profile, "install_dir"))
        # Same default as the script backend, so status() and launch() agree.
        return configured if configured is not None else self.ctx.data_dir()

    def _prefix(self) -> Path:
        # A pure path (#1465): status() asks for it. _prefix_command makes the profile folder.
        return wine_prefix(self.ctx.profile, self.ctx.data_path())

    def exec_folders(self) -> tuple[Path, ...]:
        """Folders Wine must run code from: the game's own folder and the prefix (#1861).

        The hand-added ``wine`` kind has no ``install_dir()``/``prefix()`` (other code reads
        those to tell store games apart), so the noexec guard asks this instead. An unset exe
        is left out: the launch itself explains that.
        """
        folders = [self._prefix()]
        try:
            folders.insert(0, self._target().parent)
        except BackendError:
            pass
        return tuple(folders)

    def _target(self) -> Path:
        raw = (
            profile_setting(self.ctx.profile, "exe_name")
            or profile_setting(self.ctx.profile, "launch_exe")
        )
        if not raw:
            raise BackendError(
                "No game executable is set for this profile. Open Settings → Game "
                "options and choose the .exe."
            )
        target = path_option(raw, base=self._install_dir())
        if target is None or not target.is_file():
            raise BackendError(f"game executable not found: {target}")
        return target

    def _sandbox_prefix(self) -> Path:
        return self._prefix()

    def _sandbox_game_dir(self) -> Path | None:
        install_dir = self._install_dir()
        try:
            target = self._target().resolve()
        except BackendError:
            return install_dir
        install_dir = install_dir.resolve()
        return install_dir if target.is_relative_to(install_dir) else target.parent

    def _wine_binary(self) -> Path | None:
        return path_option(profile_setting(self.ctx.profile, "wine_binary"))

    def _runner(self) -> str | None:
        """The Proton runner to use: the profile's choice, or the default family.

        A ``wine_binary`` always means that Wine. Otherwise an empty runner means
        the recommended Proton, never an auto-detected system Wine.
        """
        # Valve's Proton reads as unset here too: the game runs on Default (#2242, #2260).
        chosen = runners.profile_runner_value(self.ctx.profile)
        if chosen.lower() in ("wine", "system", "none"):
            chosen = ""
        if chosen:
            return chosen
        if self._wine_binary() is not None:
            return None
        return runners.DEFAULT_FAMILY

    def _runner_line(self, runner: str | None) -> str:
        """The launch log line for the runner: Proton or Wine, and the folder used with its
        source, so a log says which copy ran (#2165)."""
        tag = "Proton" if runner else "Wine"
        line = runners.runner_log_line(self._runner_used(runner), name=tag)
        gfx = graphicsapi.describe_launch(
            self.kind,
            profile_setting(self.ctx.profile, "graphics_api", None),
            launchargs.parse(profile_setting(self.ctx.profile, "launch_args")),
        )
        if gfx is not None:
            line = f"{line}, graphics_api: {gfx[1]}"
        return line

    def _runner_used(self, runner: str | None) -> Path | None:
        """The Proton tree ``runner`` names (a family's own pin, or a path or name), or ``None``."""
        if not runner:
            return None
        try:
            if runner in runners.RUNNERS:
                return runners.installed_pinned(runner)
            return runners.resolve_runner(runner)
        except runners.RunnerError:
            return None

    def _runner_facts(self, runner: str | None) -> dict:
        """The runner this launch uses, for the game page's failure box (#1732)."""
        wine = str(profile_setting(self.ctx.profile, "wine_binary") or "").strip() or None
        if not runner:
            return runners.launch_facts(None, wine=wine)
        path = self._runner_used(runner)
        return runners.launch_facts(path, wine=wine) if path else {}

    def _runner_path(self, runner: str) -> Path:
        """Resolve a runner tag/path the same way the Arknights backend does."""
        try:
            resolved = runners.resolve_runner(runner)
        except runners.RunnerError as exc:
            raise BackendError(str(exc)) from exc
        if resolved is None:
            raise BackendError(f"runner {runner!r} not found")
        return Path(resolved)

    def _runner_for_build(self, runner: str) -> Path:
        """A family id gets its pinned build (downloading it once); anything else resolves."""
        if runner not in runners.RUNNERS:
            return self._runner_path(runner)
        try:
            return runners.ensure_pinned(runner, emit=self.ctx.emit, cancel=self.ctx.cancel)
        except (runners.RunnerError, download.DownloadError, OSError) as exc:
            raise BackendError(f"could not set up the Proton runner: {exc}") from exc

    def _runtime_error(self) -> str | None:
        """Why no launch runtime resolves, or ``None`` when one does.

        Mirrors :meth:`_prefix_command` (the launch path) without downloading
        or creating anything: a default runner that is not installed yet is
        fetched at the first launch, so status must not call it an error.
        """
        runner = self._runner()
        if runner:
            if runner in runners.RUNNERS:
                if runners.installed_pinned(runner) is None:
                    return None  # fetched at the first launch
            else:
                try:
                    self._runner_path(runner)
                except BackendError as exc:
                    return str(exc)
            # No system or managed umu yet is not an error: the launch installs Nadare's own
            # (from the AppImage's bundled archive, else a download). Status never sets it up.
            return None
        return None

    def _patterns(self, target: Path | None = None) -> ProcessQuery:
        """Build the structured process query for this profile's game."""
        extra = profile_setting(self.ctx.profile, "process_match")
        if target is None:
            try:
                target = self._target()
            except BackendError:
                target = None
        names = (target.name,) if target is not None else ()
        return ProcessQuery(
            prefix=str(self._prefix()),
            names=names,
            match=str(extra) if extra else "",
            exe_path=str(target) if target is not None else "",
        )

    @staticmethod
    def _make_prefix_folder(prefix: Path) -> None:
        """Create a new prefix's folder, so the Sandbox can open it.

        The Sandbox binds only folders that exist. Plain Wine would create a new prefix inside
        the Sandbox's private home, and everything in it would be gone when the game ends.
        Like Wine, this makes the prefix folder only, never its parents: a missing parent is
        usually a drive that is not connected.
        """
        try:
            prefix.mkdir(exist_ok=True)
        except OSError as exc:
            raise BackendError(
                f"cannot create the Wine prefix {prefix}: {exc.strerror or exc}. "
                f"Check that {prefix.parent} exists and can be written."
            ) from exc

    def _prefix_command(
        self, args: list[str], *, sandboxed: bool = False
    ) -> tuple[list[str], dict[str, str]]:
        """Build the Wine/``umu-run`` command and environment for ``args``.

        ``sandboxed``: the command will run in the Sandbox. Inside the Flatpak that means
        ``flatpak-spawn --sandbox``, where umu (in the app's data folder, and needing the session
        bus) cannot run, so Proton runs directly like the catalog games (VMs, 2026-11-14).
        """
        prefix = self._prefix()
        prefixguard.require_owned(prefix)  # #2328: Wine refuses another user's prefix
        if prefix == self.ctx.data_path() / "prefix":
            self.ctx.data_dir()  # Wine/Proton create the prefix itself, not its parent
        env = process.build_env(
            {"pass_env": profile_setting(self.ctx.profile, "pass_env")},
            extra={"WINEPREFIX": str(prefix)},
            sandboxed=sandboxed,
        )
        runner = self._runner()
        if runner:
            runner_path = self._runner_for_build(runner)
            env["PROTONPATH"] = str(runner_path)
            env["STEAM_COMPAT_DATA_PATH"] = str(prefix)
            # Say so when this runner will upgrade the prefix first (#1422), as the other
            # Wine/Proton backends do (#2322 architecture 2).
            protoncmd.note_prefix_upgrade(
                self, prefix, runner_path, name=self.ctx.name, emit=self.ctx.emit
            )
            # Native Wayland keeps Wine in charge of its own child windows so
            # launcher dialogs/updaters behave (see the stella launcher notes).
            env.setdefault("PROTON_ENABLE_WAYLAND", "1")
            # The one umu decision every Proton game shares (#1338, #1441, #1449): an
            # installed managed copy counts as it does in status(), complete host libraries or
            # not; only a download waits for missing ones (#973).
            argv = protoncmd.proton_argv(
                args,
                proton=runner_path,
                prefix=prefix,
                env=env,
                configured=str(profile_setting(self.ctx.profile, "umu_binary", "umu-run")),
                sandboxed=sandboxed,
                emit=self.ctx.emit,
                cancel=self.ctx.cancel,
            )
        else:
            if sandboxed:
                self._make_prefix_folder(prefix)
            resolved_wine = self._wine_binary()
            argv = [
                str(resolved_wine) if resolved_wine is not None else str(first_wine()),
                *args,
            ]
            # Plain Wine would otherwise ask to download wine-mono / wine-gecko.
            overrides = [p for p in str(env.get("WINEDLLOVERRIDES") or "").split(";") if p.strip()]
            if "mscoree,mshtml=" not in overrides:
                overrides.append("mscoree,mshtml=")
            env["WINEDLLOVERRIDES"] = ";".join(overrides)
        kind = "proton" if runner else "wine"
        # The layers every Wine/Proton family shares (#2322 architecture 2).
        protoncmd.layer_game_env(
            env, self.ctx, kind=kind, runner=runner_path if runner else None, info=self.info
        )
        return argv, protoncmd.finish_game_env(
            env,
            self.ctx,
            prefix,
            kind=kind,
            runner=runner_path if runner else None,
            backend_kind=getattr(self, "kind", None),
            sandboxed=sandboxed,
            info=self.info,
        )

    def build(self) -> tuple[list[str], dict[str, str], Path, Path]:
        """Return ``(argv, env, prefix, target)`` for the profile's launch."""
        # Also reads the list text an older Settings saved (#2041; b29 final review).
        args = launchargs.parse(profile_setting(self.ctx.profile, "launch_args"))
        target = self._target()
        argv, env = self._prefix_command([str(target), *args], sandboxed=self.secure_mode_enabled())
        process.apply_first_frame_env(env)  # the game only, not wineboot or an installer
        argv = protoncmd.as_game(argv, env)  # its protonfixes run in the Sandbox too (#2380)
        argv, env = self._secure_wrap(argv, env)
        return argv, env, self._prefix(), target

    # ---- Visual C++ runtime (shared in nadare.core.vcredist) ----------------
    def _run_unwrapped(self, argv: list[str], env: dict[str, str], *, on_line) -> int:  # noqa: ANN001
        """A setup step outside the Sandbox (core/sandboxed.py asks for umu's runtime first)."""
        return stream(argv, env, on_line=on_line, cancel=self.ctx.cancel)

    def _run_in_prefix(self, argv: list[str]) -> int:
        """Run ``argv`` inside this profile's Wine/Proton prefix."""
        # Keep the prefix inside the Sandbox when Sandbox is enabled (#2318).
        sandboxed = self.secure_mode_enabled()
        if sandboxed:
            inner, inner_env = self._prefix_command(list(argv), sandboxed=True)
            cmd, env = self._wrap_prefix_run(inner, inner_env, argv)
        else:
            inner, inner_env = cmd, env = self._prefix_command(list(argv))
        try:
            return stream(
                cmd, env, on_line=lambda line: self.info(mask(line)), cancel=self.ctx.cancel
            )
        finally:
            # A direct ``proton run`` returns before Wine is done (#2322 architecture 2); the
            # wait looks for it in the command the Sandbox wrapper hides.
            protoncmd.wait_for_direct_proton(inner, inner_env, self.info)
            if sandboxed:
                self._cleanup_sandbox()

    def launch_secrets(self) -> tuple[str, ...]:
        """Values that must never appear in a log line (default: none)."""
        return ()

    def _redacted(self, text: str) -> str:
        for secret in self.launch_secrets():
            if secret:
                text = text.replace(secret, "<redacted>")
        return text

    def _run_vcredist(self) -> None:
        """Best-effort VC++ runtime step on an existing prefix.

        This backend never creates a prefix, so the step runs only when the
        profile sets ``"vcredist": true``.
        """
        if not as_bool(profile_setting(self.ctx.profile, "vcredist"), False):
            return
        vcredist.ensure(
            self._prefix(),
            profile=self.ctx.profile,
            cache_dir=paths.cache_dir() / "wine",
            run_in_prefix=self._run_in_prefix,
            emit=self.ctx.emit,
            cancel=self.ctx.cancel,
        )

    def _storage_problem(self) -> storage.StorageProblem | None:
        install_folder = path_option(profile_setting(self.ctx.profile, "install_dir"))
        if install_folder is None:
            configured = (
                profile_setting(self.ctx.profile, "exe_name")
                or profile_setting(self.ctx.profile, "launch_exe")
            )
            if isinstance(configured, str) and configured.strip():
                candidate = Path(os.path.expanduser(configured.strip()))
                if candidate.is_absolute():
                    install_folder = candidate.parent
        return storage.check_profile_storage(
            self.ctx.profile,
            install_dir=install_folder,
            prefix=self._prefix(),
            profile_name=self.ctx.name,
            data_dir=self.ctx.data_path(),
        )

    def _require_storage(self) -> None:
        problem = self._storage_problem()
        if problem is not None:
            raise BackendError(problem.message)
        prefixguard.require_usable(self._prefix())

    # ---- contract ----------------------------------------------------------
    def status(self) -> Status:
        configured = (
            profile_setting(self.ctx.profile, "exe_name")
            or profile_setting(self.ctx.profile, "launch_exe")
        )
        problem = self._storage_problem()
        if problem is not None:
            return storage.missing_status(
                problem,
                {
                    "exe": "",
                    "prefix": str(self._prefix()),
                    "runner": self._runner() or "",
                    "pids": [],
                    "renderer": getattr(self, "_renderer", None) or "",
                },
            )
        target: Path | None
        try:
            target = self._target()
        except BackendError:
            target = None
        pids = scan_pids(self._patterns(target))
        runner = self._runner()
        data = {
            "exe": str(target) if target else "",
            "prefix": str(self._prefix()),
            "runner": runner or "",
            "pids": pids,
            "renderer": getattr(self, "_renderer", None) or "",
            "can_update": False,
        }
        if target is None:
            data["can_install"] = False  # wine never installs; set the exe instead
            if not configured:
                return Status(
                    state="error",
                    message=(
                        "No game executable is set for this profile. Open Settings → "
                        "Game options and choose the .exe."
                    ),
                    data=data,
                )
            return Status(state="not_installed", message="game executable not found", data=data)
        runtime_error = self._runtime_error()
        if runtime_error is not None and not pids:
            data["can_install"] = False
            return Status(state="error", message=runtime_error, data=data)
        note = graphics.vulkan_note()
        if pids:
            message = "game is running"
        else:
            message = "installed"
        if note:
            message = f"{message} — {note}"
        return Status(
            state="running" if pids else "installed",
            running=bool(pids),
            message=message,
            data=data,
        )

    def install(self) -> None:
        raise BackendError(
            "This profile expects an already-installed game. Add the game's .exe in "
            "Settings → Game options, or remove this profile."
        )

    def update(self) -> None:
        raise BackendError("the wine backend does not update games")

    def _game_running(self) -> bool:
        """The game's processes run here, or another Flatpak window started it."""
        return bool(scan_pids(self._patterns())) or self._running_elsewhere()

    def _running_elsewhere(self) -> bool:
        """Another Flatpak window launched this prefix's game (#1455 R4-3)."""
        return running_elsewhere(self.ctx, self._prefix())

    def _run_lock(self) -> contextlib.AbstractContextManager[None]:
        """Inside the Flatpak, let other Nadare windows see this launch and ask it to stop."""
        return run_lock(self.ctx, self._prefix(), self._stop_from_elsewhere)

    def _stop_from_elsewhere(self) -> bool:
        """Another window asked to stop this game: end its processes, then the wait."""
        pids = scan_pids(self._patterns())
        if pids:
            self.info(f"stopping {len(pids)} process(es) for another Nadare window: {pids}")
            sweep_pids(pids, lambda: scan_pids(self._patterns()))
        self.ctx.cancel.cancel()
        return bool(pids)

    def launch(self) -> int:
        self._require_storage()
        with self._run_lock():
            return self._launch()

    def _launch(self) -> int:
        self.ctx.cancel.raise_if_cancelled()
        self._run_vcredist()
        try:
            argv, env, _prefix, target = self.build()
            runner = self._runner()
            tag = "Proton" if runner else "Wine"
            self.ctx.emit(Event("step", f"{tag}: launching {target.name}"))
            self.info(self._runner_line(runner), **self._runner_facts(runner))
            self.info(self._redacted("exec: " + " ".join(shlex.quote(part) for part in argv)))
            _renderer, note = graphics.effective_renderer(self.ctx.profile)
            if note:
                self.info(note)
            self._launch_wall_start = time.time()
            probe = graphics.RendererProbe(
                lambda: scan_pids(self._patterns()),
                on_result=lambda label: self.info(f"renderer: {label}"),
            ).start()
            try:
                # The setup above can take minutes; look again right before the game starts.
                operation_policy.refuse_launch_during_operation(self.ctx.name)
                return stream(
                    argv,
                    env,
                    on_line=lambda line: self.info(mask(line)),
                    cancel=self.ctx.cancel,
                    # Like a Windows shortcut: many games look for their files from here, and
                    # Wine and Proton both pass on the folder they were started in.
                    cwd=target.parent,
                    **launch_options(self.ctx.profile),
                )
            finally:
                probe.stop()
                probe.join(timeout=1.0)
                self._renderer = probe.result
                self._log_observed_graphics_api()
        finally:
            self._stop_link_relay()

    def _log_observed_graphics_api(self) -> None:
        """Record which Graphics API the game actually used next to what was chosen (#2284)."""
        try:
            self._log_observed_graphics_api_inner()
        except Exception as exc:  # noqa: BLE001 - runs in launch teardown: never hide the exit
            log.debug("graphics_api observation skipped: %s", exc)

    def _log_observed_graphics_api_inner(self) -> None:
        gfx = graphicsapi.describe_launch(
            self.kind,
            profile_setting(self.ctx.profile, "graphics_api", None),
            launchargs.parse(profile_setting(self.ctx.profile, "launch_args")),
        )
        if gfx is None:
            return
        try:
            install, prefix = gamelogs.folders(self.ctx.profile)
        except Exception:  # noqa: BLE001 - observation must never break launch teardown
            install, prefix = None, None
        if prefix is None:
            try:
                prefix = self._prefix()
            except Exception:  # noqa: BLE001
                prefix = None
        observed, source = graphicsapi.observe_api(
            getattr(self, "_renderer", None),
            install=install,
            prefix=prefix,
            since=getattr(self, "_launch_wall_start", None),
        )
        self.info(
            graphicsapi.format_observed(gfx[1], observed, source),
            observed_api=observed, api_source=source,
        )

    def stop(self) -> bool | None:
        pids = scan_pids(self._patterns())
        if pids:
            self.info(f"stopping {len(pids)} process(es): {pids}")
            sweep_pids(pids, lambda: scan_pids(self._patterns()))
        elif self._running_elsewhere():
            return stop_elsewhere(self._prefix(), self.info)
        proton: str | None = None
        runner = self._runner()
        if runner:
            if runner in runners.RUNNERS:
                pinned = runners.installed_pinned(runner)
                proton = str(pinned) if pinned is not None else None
            else:
                try:
                    proton = str(self._runner_path(runner))
                except BackendError:
                    proton = None
        stop_runner_wineserver(
            prefix=self._prefix(), proton=proton, wine_binary=self._wine_binary()
        )

    def verify(self) -> dict:
        try:
            target = self._target()
        except BackendError as exc:
            return {"verified": False, "message": str(exc)}
        return {"verified": True, "exe": str(target), "prefix": str(self._prefix())}
