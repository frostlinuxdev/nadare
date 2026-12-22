# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Subprocess helpers, child environments, running-process detection and locks.

Backends are non-interactive: they block and report through an ``Emitter``. This
module gives them one place to spawn children, forward their output as ``Event``
lines, react to cancellation, build a clean Wine/Proton environment, find a
running game by name/prefix/path, and take a per-profile lock so two mutating
operations never run at once.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import logging
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import atomicfile, launchenv, location, paths, runneruse
from .config import profile_value
from .events import Cancel, Emitter, Event, emitter, mask

#: How long ``run`` waits after a cancel before escalating to SIGKILL.
GRACE_SECONDS = 5.0
#: How long ``run`` waits for a SIGKILLed child to be reaped before giving up.
REAP_SECONDS = 5.0
LOCK_DIR_NAME = "locks"
#: Where a host ``true`` can live; NixOS has neither /bin/true nor /usr/bin/true (#2262).
TRUE_CANDIDATES = ("/bin/true", "/usr/bin/true", "/run/current-system/sw/bin/true")
log = logging.getLogger(__name__)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# child environment
# ---------------------------------------------------------------------------
_BUNDLE_QT_VARS = ("QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH")


def true_binary(exists: Callable[[str], bool] = os.path.exists) -> str:
    """The first host ``true`` that exists, for sandbox start checks (#2262).

    Only fixed, root-owned locations are considered; with none present the
    answer stays /bin/true so the check fails the way it always did.
    """
    return next((path for path in TRUE_CANDIDATES if exists(path)), TRUE_CANDIDATES[0])


def restore_host_env(environ: dict[str, str] | Any = os.environ) -> None:
    """Undo the PyInstaller bootloader's ``LD_LIBRARY_PATH`` in a frozen build.

    The bootloader points ``LD_LIBRARY_PATH`` at the bundle's private libs and
    keeps the caller's value in ``LD_LIBRARY_PATH_ORIG``. Left alone, every child
    (Proton, Wine, host tools) would load those libs too, e.g. Proton's Python
    loses SSL. This process's loader already has its paths, so restoring the
    host value only affects children. A frozen ``sys.executable -m`` helper gets
    the bundle path again from its own bootloader.
    """
    orig = environ.pop("LD_LIBRARY_PATH_ORIG", None)
    if orig:
        environ["LD_LIBRARY_PATH"] = orig
    else:
        environ.pop("LD_LIBRARY_PATH", None)
    # The PyQt6 runtime hook points Qt at the bundle; host children (xdg-open
    # and other Qt apps) must not load those plugins.
    for key in _BUNDLE_QT_VARS:
        environ.pop(key, None)


def _xdg_home(value: Path) -> str:
    """``paths`` return ``<XDG>/nadare``; the env var is the parent."""
    return str(value.parent)


#: Python-launcher variables a game/Proton child must not inherit: Proton's own
#: ``proton`` script is ``#!/usr/bin/env python3`` and is sensitive to them.
_PYTHON_ENV_VARS = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONEXECUTABLE",
    "VIRTUAL_ENV",
    "PIP_REQUIRE_VIRTUALENV",
)
#: Version-manager shim directories (they resolve ``python3`` through a launcher
#: that may not exist inside a container or after an uninstall).
_SHIM_MARKERS = (
    "/.pyenv/shims",
    "/.asdf/shims",
    "/.rbenv/shims",
    "/mise/shims",
    "/.local/share/shims",
)
_SYSTEM_DIRS = ("/usr/bin", "/bin")
#: Credential-looking variables (matched case-insensitively) never reach a game.
_SECRET_SUFFIXES = (
    "_TOKEN",
    "_SECRET",
    "_API_KEY",
    "_APIKEY",
    "_ACCESS_KEY",
    "_SECRET_KEY",
    "_PRIVATE_KEY",
    "_PASSWORD",
    "_PASSWD",
    "_CREDENTIALS",
)
_SECRET_PREFIXES = ("AWS_", "SSH_", "GPG_", "CZN_")


def _system_python_exists() -> bool:
    return any(os.access(os.path.join(d, "python3"), os.X_OK) for d in _SYSTEM_DIRS)


def is_secret_name(name: str) -> bool:
    upper = name.upper()
    return upper.endswith(_SECRET_SUFFIXES) or upper.startswith(_SECRET_PREFIXES)


def drop_secret_env(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``env`` without credential-looking variables (see :func:`sanitize_game_env`).

    For launches that start the user's own programs (a script, the Steam client): only the
    secrets go; ``PATH`` and the Python variables stay as the user set them (#811).
    """
    return {key: value for key, value in env.items() if not is_secret_name(key)}


def sanitize_game_env(
    env: Mapping[str, str], *, preserve: Iterable[str] = ()
) -> dict[str, str]:
    """A copy of ``env`` that is safe to hand to Proton/Wine/umu.

    Drops credential-looking variables (``*_TOKEN``, ``*_SECRET``, ``*_API_KEY``,
    ``*_PASSWORD`` and the like, and ``AWS_``/``SSH_``/``GPG_``/``CZN_`` names; a bare ``*KEY``
    stays, it names harmless graphics and input variables) and relative ``PATH`` entries (``.``
    lets a cwd binary shadow a bare Proton/umu helper). When there is a system
    ``python3`` it also drops the Python launcher variables and takes
    version-manager shims and an active virtualenv's ``bin`` off ``PATH`` (a stale
    ``pyenv`` shim ahead of ``/usr/bin`` makes ``proton``'s ``env python3`` exit
    127). That last cleanup is skipped when there is no system ``python3`` to fall
    back to, so a machine whose only Python is a shim keeps working.
    Names in ``preserve`` restore deliberate user/backend settings afterwards.
    """
    out = {key: value for key, value in env.items() if not is_secret_name(key)}
    venv = out.get("VIRTUAL_ENV", "").rstrip("/")
    has_system_python = _system_python_exists()
    if has_system_python:
        for name in _PYTHON_ENV_VARS:
            out.pop(name, None)
    kept: list[str] = []
    for entry in out.get("PATH", "").split(":"):
        norm = entry.rstrip("/")
        if not norm.startswith("/"):
            continue
        if (
            has_system_python
            and any(marker in norm + "/" or norm.endswith(marker) for marker in _SHIM_MARKERS)
        ):
            continue
        if has_system_python and venv and (norm == venv + "/bin" or norm.startswith(venv + "/")):
            continue
        kept.append(entry)
    if has_system_python:
        for system in _SYSTEM_DIRS:
            if system not in kept:
                kept.append(system)
    if "PATH" in out:
        out["PATH"] = ":".join(kept)
    # Explicit user/backend values have already passed the reserved-name checks.
    out.update({key: env[key] for key in preserve if key in env})
    return out


#: Token names that belong to the launcher (or another host tool), never to a game.
_SECRET_ENV_NAMES = frozenset({"GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT", "SGDB_API_KEY"})
_SECRET_ENV_SUFFIXES = ("TOKEN", "SECRET", "PASSWORD", "KEY")


def child_environ(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of ``base`` (default ``os.environ``) without launcher secrets.

    Games, installers and Wine/Proton children must not see the user's GitHub
    token or any other ``NADARE_*`` credential. Deliberate paths such as
    ``CZN_CREDENTIAL_IN``/``CZN_CREDENTIAL_OUT`` and harmless ``NADARE_*``
    switches are kept.
    """
    env = dict(os.environ if base is None else base)
    for name in list(env):
        if name in _SECRET_ENV_NAMES or (
            name.startswith("NADARE_") and name.endswith(_SECRET_ENV_SUFFIXES)
        ):
            del env[name]
    return env


#: Launch variables a backend pins itself. A profile or caller ``extra_env`` must
#: not move them, or the game starts in a different prefix than the one status,
#: Stop and the vcredist install use.
LAUNCH_RESERVED_ENV = frozenset({"WINEPREFIX", "STEAM_COMPAT_DATA_PATH", "PROTONPATH"})

#: Environment that pins a publisher/silent installer to XWayland. The native
#: Wayland driver makes some installer windows (WebView2) exit silently.
INSTALLER_ENV = {"PROTON_ENABLE_WAYLAND": "0"}


def installer_env() -> dict[str, str]:
    """A fresh environment for running a publisher installer on XWayland."""
    return dict(INSTALLER_ENV)


def apply_extra_env(
    env: dict[str, str],
    extra: Mapping[str, str] | None,
    *,
    reserved: Iterable[str] = (),
) -> dict[str, str]:
    """Merge ``extra`` into ``env``; a ``reserved`` variable keeps its value.

    A conflicting reserved value is ignored with a warning instead of silently
    redirecting the launch. ``WINEDLLOVERRIDES`` is merged rather than replaced: a
    game's own setup names one or two DLLs, and the renderer's overrides set
    earlier in ``env`` must survive for the other DLLs. An empty value still
    replaces (it asks for no overrides at all).
    """
    for key, value in (extra or {}).items():
        key, value = str(key), str(value)
        if key in reserved:
            if env.get(key) != value:
                log.warning("ignoring %s from extra env: the launch pins it", key)
            continue
        # The Vulkan loader checks presence, so "0" must remove the switch entirely.
        if key == "DISABLE_LSFGVK" and value in ("0", ""):
            env.pop(key, None)
        elif key == "WINEDLLOVERRIDES" and value.strip():
            # Imported here: nativedll pulls in download, which reaches back to process.
            from . import nativedll  # noqa: PLC0415 - avoid an import cycle

            env[key] = nativedll.merge_player_winedlloverrides(env.get(key, ""), value)
        else:
            env[key] = value
    return env


def build_env(
    profile: Mapping[str, Any] | None = None,
    extra: Mapping[str, str] | None = None,
    *,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a child environment.

    Only the host variables allowed by :mod:`launchenv` or profile ``pass_env``
    are inherited, so ``DISPLAY``, ``WAYLAND_DISPLAY``, ``XAUTHORITY``,
    ``DBUS_SESSION_BUS_ADDRESS`` and friends survive; Nadare's XDG roots are then
    pinned so children never write to a hard-coded ``~/.local``. Profile
    ``prefix``/``runner`` become ``WINEPREFIX``/``PROTONPATH`` when set. ``extra``
    is merged last and can override anything except the profile's own prefix and
    runner: a declared
    prefix also pins ``WINEPREFIX`` and ``STEAM_COMPAT_DATA_PATH``, a declared
    runner pins ``PROTONPATH``. A conflicting ``extra`` value for those is ignored
    with a warning.
    """
    env = launchenv.inherit(os.environ if base is None else base, profile)
    # Prefix allow-list entries must not implicitly opt host credentials in.
    passed = launchenv.pass_names(profile)
    dropped = tuple(sorted(key for key in env if key not in passed and is_secret_name(key)))
    for key in dropped:
        del env[key]
    if dropped:
        log.debug("Launch environment dropped credential names: %s", ", ".join(dropped))

    env["XDG_DATA_HOME"] = _xdg_home(paths.data_dir())
    env["XDG_CONFIG_HOME"] = _xdg_home(paths.config_dir())
    env["XDG_STATE_HOME"] = _xdg_home(paths.state_dir())
    env["XDG_CACHE_HOME"] = _xdg_home(paths.cache_dir())
    if "XDG_RUNTIME_DIR" not in env and hasattr(os, "getuid"):
        runtime = Path(f"/run/user/{os.getuid()}")
        try:
            if runtime.is_dir() and runtime.stat().st_uid == os.getuid():
                env["XDG_RUNTIME_DIR"] = str(runtime)
        except OSError:
            pass

    reserved: set[str] = set()
    if profile:
        prefix = (location._setting(profile, "prefix") or "").strip()
        if prefix:
            env["WINEPREFIX"] = str(Path(prefix).expanduser())
            reserved.update(("WINEPREFIX", "STEAM_COMPAT_DATA_PATH"))
        runner = str(profile.get("runner") or "").strip()
        if runner:
            env["PROTONPATH"] = str(Path(runner).expanduser())
            reserved.add("PROTONPATH")
        # Wine's own err: lines stay on (only fixme is off): "noexec filesystem?" and the like
        # are often the only words on why a game stopped (2026-11-26). A host or profile value wins.
        env.setdefault("WINEDEBUG", WINEDEBUG_DEFAULT)

    # The Flatpak lsfg-vk extension can crash games when its profile lacks the DLL.
    env.setdefault("DISABLE_LSFGVK", "1")
    configured = profile_value(profile or {}, "extra_env")
    apply_extra_env(env, configured if isinstance(configured, dict) else None, reserved=reserved)
    apply_extra_env(env, extra, reserved=reserved)
    return env


#: Wine channels a launch logs unless the host or the profile sets WINEDEBUG.
WINEDEBUG_DEFAULT = "fixme-all"


#: #1821: the translation-layer log levels the launch sheet's first-frame signal needs.
#: Proton sets both levels to none when PROTON_LOG is unset, and DXVK writes per-exe
#: .log files unless told to use stderr only.
FIRST_FRAME_ENV = {
    "DXVK_LOG_LEVEL": "info",
    "DXVK_LOG_PATH": "none",
    "VKD3D_DEBUG": "info",
}


def apply_first_frame_env(env: dict[str, str]) -> dict[str, str]:
    """Ask DXVK/VKD3D for their presenter line, for the game launch only (#1821).

    ``setdefault``, so a profile or host value wins. The shared :func:`build_env`
    deliberately leaves these out: only the command that starts the game (or the
    publisher launcher that starts it) needs them, not wineboot, an installer, a
    script, whose output would only grow.
    """
    for name, value in FIRST_FRAME_ENV.items():
        env.setdefault(name, value)
    return env


# ---------------------------------------------------------------------------
# process detection
# ---------------------------------------------------------------------------
@dataclass
class ProcessInfo:
    pid: int
    name: str
    cmdline: list[str] = field(default_factory=list)
    exe: str | None = None

    @property
    def joined(self) -> str:
        return " ".join(self.cmdline)


def _read_cmdline(
    pid: int, root: Path = Path("/proc")
) -> tuple[list[str], str | None, str]:
    base = root / str(pid)
    try:
        raw = (base / "cmdline").read_bytes()
    except OSError:
        return [], None, ""
    parts = [p for p in raw.split(b"\x00") if p]
    cmdline = [p.decode("utf-8", "replace") for p in parts]
    try:
        exe = os.readlink(base / "exe")
    except OSError:
        exe = None
    try:
        # The kernel cuts comm at 15 bytes, which can split a multi-byte character (#928).
        name = (base / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        # Fall back to the first token of the command line.
        name = Path(cmdline[0]).name if cmdline else ""
    return cmdline, exe, name


def iter_processes() -> Iterator[ProcessInfo]:
    """Yield the current process table from ``/proc`` (Linux only)."""
    try:
        entries = sorted(p.name for p in Path("/proc").iterdir() if p.name.isdigit())
    except OSError:
        return
    for entry in entries:
        try:
            pid = int(entry)
        except ValueError:
            continue
        if pid == os.getpid():
            continue
        cmdline, exe, name = _read_cmdline(pid)
        if not cmdline and not exe:
            continue
        yield ProcessInfo(pid=pid, name=name or Path(cmdline[0]).name, cmdline=cmdline, exe=exe)


@dataclass(frozen=True)
class ProcessRecord:
    """One same-user process captured for a shared status-probe round."""

    pid: int
    argv: list[str]
    environ: dict[str, str]
    started: str | None


class ProcessScanRound:
    """Lazy, immutable process snapshot shared only within an explicit probe round."""

    def __init__(self, proc_root: str | os.PathLike[str] = "/proc") -> None:
        self.proc_root = Path(proc_root)
        self._lock = threading.Lock()
        self._records: tuple[ProcessRecord, ...] | None = None

    def records(self) -> tuple[ProcessRecord, ...]:
        if self._records is not None:
            return self._records
        with self._lock:
            if self._records is not None:
                return self._records
            try:
                entries = list(self.proc_root.iterdir())
            except OSError:
                self._records = ()
                return self._records
            records: list[ProcessRecord] = []
            me, uid = os.getpid(), os.getuid()
            real_proc = self.proc_root == Path("/proc")
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid == me:
                    continue
                try:
                    if entry.stat().st_uid != uid:
                        continue
                    started_before = _pid_starttime(pid) if real_proc else None
                    raw = (entry / "cmdline").read_bytes()
                    argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
                    if not argv:
                        continue
                    try:
                        env_raw = (entry / "environ").read_bytes()
                    except OSError:
                        env_raw = b""
                    environ: dict[str, str] = {}
                    for part in env_raw.split(b"\0"):
                        if not part:
                            continue
                        key, _, value = part.partition(b"=")
                        environ[key.decode("utf-8", "replace")] = value.decode(
                            "utf-8", "replace"
                        )
                    started_after = _pid_starttime(pid) if real_proc else None
                    if started_after != started_before:
                        continue
                    records.append(ProcessRecord(pid, argv, environ, started_after))
                except OSError:
                    continue
            self._records = tuple(records)
            return self._records


def prefix_pids(
    prefix: str | os.PathLike[str],
    proc_root: str | os.PathLike[str] = "/proc",
    *,
    scan: ProcessScanRound | None = None,
) -> list[int]:
    """PIDs of this user's processes whose ``WINEPREFIX`` / ``STEAM_COMPAT_DATA_PATH`` is
    ``prefix`` (or the ``pfx`` folder Proton keeps in it): whatever Wine runs in that prefix.
    ``scan`` reuses one snapshot when many prefixes are asked at once."""
    want = {os.path.realpath(os.fspath(prefix)), os.path.realpath(os.path.join(prefix, "pfx"))}
    hits: list[int] = []
    for record in (scan or ProcessScanRound(proc_root)).records():
        for key in ("WINEPREFIX", "STEAM_COMPAT_DATA_PATH"):
            value = record.environ.get(key)
            if value and os.path.realpath(value) in want:
                hits.append(record.pid)
                break
    return hits


_PROCESS_SCAN_LOCAL = threading.local()


@contextmanager
def use_process_scan_round(round_: ProcessScanRound):
    """Bind one snapshot to the current status worker thread."""
    previous = getattr(_PROCESS_SCAN_LOCAL, "round", None)
    _PROCESS_SCAN_LOCAL.round = round_
    try:
        yield
    finally:
        _PROCESS_SCAN_LOCAL.round = previous


def current_process_scan_round() -> ProcessScanRound | None:
    """Return the snapshot bound to this worker, if it belongs to a probe round."""
    value = getattr(_PROCESS_SCAN_LOCAL, "round", None)
    return value if isinstance(value, ProcessScanRound) else None


def _under_prefix(value: str, prefix: str) -> bool:
    """True when ``value`` is ``prefix`` or a path *below* it.

    A bare ``startswith`` lets ``/a/b`` match ``/a/bc``; require exact equality
    or a path separator at the boundary.
    """
    if value == prefix:
        return True
    if not value.startswith(prefix):
        return False
    return value[len(prefix) :].startswith(os.sep)


def find_processes(
    *,
    prefix: str | os.PathLike[str] | None = None,
    name: str | None = None,
    cmdline_contains: str | None = None,
) -> list[ProcessInfo]:
    """Return processes matching any supplied criterion.

    ``prefix`` matches the executable path or any argument that is the prefix or
    sits below it (e.g. a game install directory); ``name`` matches the basename
    of the executable or the kernel ``comm``; ``cmdline_contains`` is a
    case-insensitive substring of the full command line.
    """
    prefix_s = str(Path(prefix).expanduser()) if prefix else None
    needle = cmdline_contains.lower() if cmdline_contains else None
    out: list[ProcessInfo] = []
    for proc in iter_processes():
        if name:
            first = Path(proc.cmdline[0]).name if proc.cmdline else ""
            if proc.name != name and first != name:
                continue
        if prefix_s:
            candidates = [proc.exe or ""] + proc.cmdline
            if not any(_under_prefix(c, prefix_s) for c in candidates):
                continue
        if needle and needle not in proc.joined.lower():
            continue
        out.append(proc)
    return out


def is_running(
    *,
    prefix: str | os.PathLike[str] | None = None,
    name: str | None = None,
    cmdline_contains: str | None = None,
) -> bool:
    return bool(find_processes(prefix=prefix, name=name, cmdline_contains=cmdline_contains))


def _pid_starttime(pid: int, root: Path = Path("/proc")) -> str | None:
    """Start time (clock ticks since boot) of ``pid``, or ``None`` if unreadable.

    Two different processes never share a start time, so a changed value across
    the grace window means the PID was recycled onto an unrelated process.
    """
    try:
        data = (root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        # Field 22; the comm (field 2) may contain spaces/parens, so split on
        # the last ')' and index from there (field 3 is index 0).
        return data.rsplit(")", 1)[1].split()[19]
    except (IndexError, ValueError):
        return None


def pid_alive(pid: int, root: Path = Path("/proc")) -> bool:
    """True when ``pid`` names a running process here, not a zombie.

    ``os.kill(pid, 0)`` still succeeds for a zombie: in a container without an init that
    reaps orphans, a killed process stays state ``Z`` forever. The process state in
    ``/proc/<pid>/stat`` tells the two apart.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # exists, another user's process
    except (OSError, OverflowError):
        return False
    try:
        data = (root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        state = data.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def process_age_seconds(pid: int, root: Path = Path("/proc")) -> float | None:
    """How long ``pid`` has been running, in seconds, or ``None`` when it cannot be read."""
    ticks = _pid_starttime(pid, root)
    if ticks is None:
        return None
    try:
        uptime = float((root / "uptime").read_text(encoding="utf-8").split()[0])
        hertz = os.sysconf("SC_CLK_TCK")
        return max(0.0, uptime - int(ticks) / hertz)
    except (OSError, ValueError, IndexError):
        return None


def terminate(pid: int, *, grace: float = GRACE_SECONDS) -> bool:
    """SIGTERM a pid, escalating to SIGKILL. Returns True if it had to be killed."""
    started = _pid_starttime(pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return False
        time.sleep(0.1)
    # Revalidate identity before escalating: if the process exited and the PID
    # was recycled, SIGKILL must not land on a bystander.
    if started is not None:
        now = _pid_starttime(pid)
        if now is None or now != started:
            return False
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    return True


# ---------------------------------------------------------------------------
# spawning / running
# ---------------------------------------------------------------------------
def spawn(
    args: Sequence[str | os.PathLike[str]],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    stdin: int | None = subprocess.DEVNULL,
    stdout: int | None = subprocess.PIPE,
    stderr: int | None = subprocess.STDOUT,
    start_new_session: bool = True,
    **popen_kwargs: Any,
) -> subprocess.Popen[str]:
    """Start a child process with sane defaults (own session, no stdin).

    ``start_new_session=True`` keeps Ctrl-C on the terminal from racing the
    launcher's own handler and lets us signal the whole process group.
    """
    cmd = [str(a) for a in args]
    # A child may write bytes that are not valid text (a game's legacy-encoded string): decoding
    # them strictly kills the reader thread, loses the rest of the output and, once the pipe is
    # full, blocks the child (#976).
    popen_kwargs.setdefault("errors", "replace")
    return subprocess.Popen(  # noqa: S603 - args are backend-controlled
        cmd,
        env=dict(env) if env is not None else None,
        cwd=str(cwd) if cwd is not None else None,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        text=True,
        bufsize=1,
        start_new_session=start_new_session,
        **popen_kwargs,
    )


def run(
    args: Sequence[str | os.PathLike[str]],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    capture: bool = False,
    check: bool = False,
    stream: bool = True,
    forward_stderr: bool = True,
    before_stop: Callable[[], object] | None = None,
    **popen_kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a child to completion, forwarding output and honouring cancellation.

    ``emit`` receives one ``log`` event per output line (unless ``stream`` is
    False), a ``status`` event for the spawn, and an ``error`` event on failure.
    ``capture`` collects the same lines on ``CompletedProcess.stdout``. On
    cancel ``before_stop`` runs first (a game is asked to close and given a
    grace to save), then the child's process group is told to stop and
    ``Cancelled`` is raised.
    """
    with runneruse.hold(args, env):
        return _run(
            args,
            env=env,
            cwd=cwd,
            emit=emit,
            cancel=cancel,
            capture=capture,
            check=check,
            stream=stream,
            forward_stderr=forward_stderr,
            before_stop=before_stop,
            **popen_kwargs,
        )


def _run(
    args: Sequence[str | os.PathLike[str]],
    *,
    env: Mapping[str, str] | None,
    cwd: str | os.PathLike[str] | None,
    emit: Emitter | None,
    cancel: Cancel | None,
    capture: bool,
    check: bool,
    stream: bool,
    forward_stderr: bool,
    before_stop: Callable[[], object] | None,
    **popen_kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    say = emitter(emit)
    say(Event("status", mask(f"$ {' '.join(str(a) for a in args)}"), data={"stage": "spawn"}))

    # Not forwarded = discarded: a pipe nobody reads blocks a chatty child forever (final round).
    stderr_mode = subprocess.STDOUT if forward_stderr else subprocess.DEVNULL
    proc = spawn(args, env=env, cwd=cwd, stderr=stderr_mode, **popen_kwargs)
    # Keep the group id: once the direct child is reaped ``getpgid(proc.pid)``
    # fails, but the group can still hold grandchildren we must signal.
    try:
        pgid: int | None = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    lines: list[str] = []
    # Bounded so a chatty child cannot pile its whole output up in memory when
    # the caller did not ask for capture; the reader blocks until we drain.
    line_q: queue.Queue[str | None] = queue.Queue(maxsize=1024)

    def _reader() -> None:
        if proc.stdout is None:
            raise RuntimeError("child process has no stdout pipe")
        try:
            for line in proc.stdout:
                line_q.put(line.rstrip("\n"))
        finally:
            line_q.put(None)

    from . import runlog as _runlog

    reader = _runlog.spawn_thread(_reader, name="nadare-run-reader", daemon=True)
    reader.start()

    def _drain() -> None:
        while True:
            try:
                item = line_q.get_nowait()
            except queue.Empty:
                return
            if item is None:
                continue
            if capture:
                lines.append(item)
            if stream:
                say(Event("log", item))

    def _wait_reaped() -> None:
        try:
            proc.wait(timeout=REAP_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("child %s not reaped %ss after SIGKILL", proc.pid, REAP_SECONDS)

    def _consume(item: str | None) -> None:
        if item is None:
            return
        if capture:
            lines.append(item)
        if stream:
            say(Event("log", item))

    def _run_before_stop() -> None:
        try:
            before_stop()
        except Exception:  # noqa: BLE001 - a failed polite step escalates
            log.warning("the polite stop step failed", exc_info=True)

    try:
        cancelled = False
        polite_done = before_stop is None
        polite: threading.Thread | None = None
        while proc.poll() is None:
            if cancel is not None and cancel.cancelled:
                cancelled = True
                if not polite_done:
                    polite_done = True
                    # In a thread so this loop keeps reading the child's output: a game
                    # writing its shutdown log would otherwise block on the bounded queue
                    # (or the pipe) and never reach the save the polite step waits for.
                    polite = threading.Thread(
                        target=_run_before_stop, name="nadare-run-polite", daemon=True
                    )
                    polite.start()
                if polite is not None and polite.is_alive():
                    try:
                        _consume(line_q.get(timeout=0.1))
                    except queue.Empty:
                        pass
                    continue
                # The polite step is over: only signal what is still running.
                if proc.poll() is None:
                    _signal_group(proc)
                break
            try:
                item = line_q.get(timeout=0.1)
            except queue.Empty:
                continue
            _consume(item)
        while polite is not None and polite.is_alive():
            # The child may have exited while the polite step waited for it: keep reading
            # (its own grace bounds it) so a descendant still writing is not blocked, and
            # the output is delivered before we return.
            try:
                _consume(line_q.get(timeout=0.1))
            except queue.Empty:
                pass

        try:
            proc.wait(timeout=GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            _signal_group(proc, force=True, pgid=pgid)
            _wait_reaped()
        if cancelled:
            # The direct child may have exited on the polite step or on SIGTERM while a
            # grandchild ignored it and keeps the stdout pipe open. Give whatever is left
            # in the saved group the same bounded TERM-then-KILL as below, instead of
            # killing it out of hand: a descendant finishing its own shutdown must get the
            # chance (#1421 review).
            if pgid is not None:
                _stop_orphaned_group(pgid)
            elif proc.poll() is None:
                _signal_group(proc, force=True, pgid=pgid)
        # Drain while the reader winds down: with a bounded queue it may be blocked
        # on a put until we take items out.
        deadline = time.monotonic() + (5.0 if cancelled else 1.0)
        while reader.is_alive() and time.monotonic() < deadline:
            _drain()
            reader.join(timeout=0.05)
        _drain()
        if reader.is_alive():
            # The direct child is gone but a grandchild (a game or wineserver that
            # outlived its launcher) still holds the pipe. Keep consuming it in the
            # background: leaving the bounded queue full would block the child on
            # its next write, and closing our end would turn that write into
            # SIGPIPE. The reader ends when the last writer closes the pipe.
            def _drain_rest() -> None:
                while reader.is_alive():
                    try:
                        line_q.get(timeout=0.2)
                    except queue.Empty:
                        continue

            threading.Thread(
                target=_drain_rest, name="nadare-run-drain", daemon=True
            ).start()

        cp = subprocess.CompletedProcess(
            list(str(a) for a in args),
            proc.returncode,
            "\n".join(lines) if capture else None,
            None,
        )
        if cancelled:
            raise _cancelled_exc()
        if check and cp.returncode != 0:
            say(
                Event(
                    "error",
                    f"command failed ({cp.returncode}): {cp.args[0]}",
                    data={"code": cp.returncode},
                )
            )
            raise subprocess.CalledProcessError(cp.returncode, cp.args, cp.stdout)
        return cp
    except BaseException:
        # An interrupt (a second Ctrl-C) or a raising emitter must not unwind
        # past a live child: it would outlive the CLI and release the profile
        # lock while still writing to the same files.
        if proc.poll() is None:
            _signal_group(proc, pgid=pgid)
            try:
                try:
                    proc.wait(timeout=GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                # Always escalate the group, even if this wait is itself interrupted:
                # the leader may have exited on SIGTERM while a grandchild ignored it
                # and still holds the profile's files.
                _signal_group(proc, force=True, pgid=pgid)
                _wait_reaped()
        else:
            # The leader already exited, but its descendants (a game, wineserver) may still be
            # in its group and would keep running while the caller releases the profile (#896).
            _stop_orphaned_group(pgid)
        if reader.is_alive():
            # The reader may be blocked on a put into the full queue; nobody reads it any more.
            # Discard the rest in the background so the thread can reach EOF and end (#1207 b083).
            def _discard_rest() -> None:
                while reader.is_alive() or not line_q.empty():
                    try:
                        line_q.get(timeout=0.2)
                    except queue.Empty:
                        continue

            threading.Thread(
                target=_discard_rest, name="nadare-run-drain", daemon=True
            ).start()
        raise


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return False
    return True


def _stop_orphaned_group(pgid: int | None) -> None:
    """Terminate, then kill, whatever is left in ``pgid`` after its leader exited.

    The group id is the one this call started (its leader's pid); while any member lives the
    kernel cannot hand that number to another group, so this only ever reaches our own
    descendants. Nothing is signalled when the group is already empty."""
    if pgid is None or not _group_alive(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + min(GRACE_SECONDS, 2.0)
    while time.monotonic() < deadline and _group_alive(pgid):
        time.sleep(0.05)
    if _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass


def _signal_group(
    proc: subprocess.Popen[Any], *, force: bool = False, pgid: int | None = None
) -> None:
    sig = signal.SIGKILL if force else signal.SIGTERM
    if pgid is None:
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None
    if pgid is not None:
        try:
            os.killpg(pgid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill() if force else proc.terminate()
    except OSError:
        pass


def _cancelled_exc() -> BaseException:
    from .events import Cancelled

    return Cancelled("operation cancelled")


def which(name: str, *, env: Mapping[str, str] | None = None) -> str | None:
    return shutil.which(name, path=(env or os.environ).get("PATH"))


# ---------------------------------------------------------------------------
# per-profile lock
# ---------------------------------------------------------------------------
#: ``flock`` errno values meaning the filesystem cannot lock at all, rather than "held".
_FLOCK_UNAVAILABLE = atomicfile.FLOCK_UNSUPPORTED | {errno.EINVAL}


def flock_unavailable(exc: OSError) -> bool:
    """Whether ``exc`` means this filesystem has no ``flock`` support."""
    return exc.errno in _FLOCK_UNAVAILABLE


#: Seconds a non-blocking ``acquire`` retries, enough to outlast a status probe.
_PROBE_GRACE = 0.05


class ProfileLock:
    """An advisory ``flock`` guarding mutating operations on one profile.

    Usage::

        with ProfileLock("my-game"):
            ...

    ``acquire`` is non-blocking by default; pass ``wait`` seconds to poll. A
    lost lock raises :class:`ProfileLockError`.
    """

    #: File suffix; subclasses use another one so their lock is independent.
    suffix = ".lock"

    def __init__(self, profile: str, *, wait: float = 0.0, poll: float = 0.2) -> None:
        self.profile = profile
        self.wait = wait
        self.poll = poll
        self.path = paths.state_dir() / LOCK_DIR_NAME / f"{_safe(profile)}{self.suffix}"
        self._fd: int | None = None

    def acquire(self) -> ProfileLock:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Never through a symlink: acquire truncates the file (audit 11-30 P07 F8).
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise ProfileLockError(
                f"cannot use the lock folder {self.path.parent}: {exc.strerror or exc}",
                unusable=True,
            ) from None
        # A status probe holds the lock for an instant (``_lock_in_progress``); a short
        # grace keeps it from refusing a real operation (audit 11-30 P07 F3).
        deadline = time.monotonic() + max(self.wait, _PROBE_GRACE)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if flock_unavailable(exc):
                    # No flock on this filesystem is not "busy" (#2322; as installlock, #1307).
                    log.warning("file locking is unsupported on %s: %s", self.path, exc)
                    break
                now = time.monotonic()
                if now >= deadline:
                    os.close(fd)
                    raise ProfileLockError(f"profile {self.profile!r} is busy") from None
                time.sleep(self.poll if self.wait > 0 else min(0.01, deadline - now))
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError:
            pass
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(self._fd)
        self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> ProfileLock:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


class OperationLock(ProfileLock):
    """Serialises install, update, repair, remake-prefix and Remove per profile.

    A separate lock file from :class:`ProfileLock`, which CZN holds for token
    rotation inside those same operations, so the two never block each other.
    """

    suffix = ".ops.lock"


class PredownloadLock(ProfileLock):
    """Marks that a predownload is running, so Play may still start the game.

    The predownload also holds the OperationLock (install/update/Move/Remove stay away),
    but this second, independent lock lets a launch tell a predownload apart from them.
    """

    suffix = ".predl.lock"


#: What the user sees when an :class:`OperationLock` is already held.
OPERATION_BUSY = (
    "Another Nadare window or command is installing, updating or removing {name}. "
    "Wait for it to finish and try again."
)

#: What the user sees when a launch is refused because an operation is running.
OPERATION_IN_PROGRESS = (
    "An install/update/repair for {name} is in progress; wait for it to finish, then launch again."
)


def _lock_in_progress(profile: str, lock_class: type[ProfileLock]) -> bool:
    """Whether ``lock_class`` for ``profile`` is currently held.

    A launch may run for hours, so it must not take the lock itself; it only
    probes it without blocking. The probe opens the existing lock file, tries
    the lock and releases or closes it immediately, so it never keeps the lock.
    """
    lock = lock_class(profile)
    try:
        fd = os.open(lock.path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return False  # no lock file means nobody ever took the lock
    try:
        try:
            # Shared: two probes never see each other, a real holder still blocks it.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            # Only "somebody holds it" counts. A filesystem that cannot lock at all
            # (ENOLCK, ENOTSUP...) must not make every launch look refused forever.
            if flock_unavailable(exc):
                return False
            return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def operation_in_progress(profile: str) -> bool:
    """Whether an :class:`OperationLock` for ``profile`` is currently held."""
    return _lock_in_progress(profile, OperationLock)


def predownload_in_progress(profile: str) -> bool:
    """Whether a :class:`PredownloadLock` for ``profile`` is currently held."""
    return _lock_in_progress(profile, PredownloadLock)


def launch_blocked(profile: str) -> bool:
    """A launch is only blocked by an operation other than a predownload.

    A predownload holds both locks; seeing the predownload lock means the game may still start.
    """
    return operation_in_progress(profile) and not predownload_in_progress(profile)


class ProfileLockError(RuntimeError):
    """Another Nadare operation already holds the profile lock, or it cannot be taken."""

    def __init__(self, message: str, *, unusable: bool = False) -> None:
        super().__init__(message)
        self.unusable = unusable


def _safe(name: str) -> str:
    """Map a profile name to a lock filename: readable slug + name digest.

    A plain character collapse is many-to-one (``a b`` and ``a_b`` would share a
    lock file), so a digest of the original name is appended to keep distinct
    profiles on distinct locks.
    """
    keep = [c if (c.isalnum() or c in "-_.") else "_" for c in name]
    slug = "".join(keep).strip("._") or "profile"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    return f"{slug[:100]}-{digest}"
