# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Flatpak Sandbox in the Steam Runtime, opt-in (#2395).

The Flatpak Sandbox (``gamesandbox.wrap_flatpak``) runs Proton directly on the Flatpak runtime,
which lacks the Steam Runtime's libraries (its 32-bit C library, which winetricks verbs need,
and the graphics stack Proton is built against). pressure-vessel can prepare a Steam Runtime
tree without starting anything (``--only-prepare``); the game then starts in the same sealed
``flatpak-spawn --sandbox`` with that tree as ``/usr`` and ``/app``. The sandbox gets nothing new:
same exposed folders, no session bus.

What pressure-vessel would hand its own child is done here:
- the graphics env (driver, Vulkan and EGL lists), worked out from the tree's ``overrides``;
- ``pv-adverb``, which writes the tree's ``ld.so.cache`` and locales, and holds a read lock on
  the tree so the next prepare's cleanup (``--gc-runtimes``) leaves it alone.

A tree names the exact host graphics libraries it links to, so a driver or runtime update makes
an old tree wrong without any error: every launch prepares a new one (about 1.5 s).
"""

from __future__ import annotations

import fcntl
import logging
import os
import struct
import subprocess
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import process
from .config import as_bool

log = logging.getLogger(__name__)

#: Where pressure-vessel puts the host's graphics stack inside the tree.
OV = "/usr/lib/pressure-vessel/overrides"

#: ``1`` or ``0`` overrides the setting (for a test run without touching the config).
ENV_SWITCH = "NADARE_SANDBOX_RUNTIME"
CONFIG_KEY = "sandbox_steam_runtime"

_ARCHES = ("x86_64-linux-gnu", "i386-linux-gnu")
_ADVERB = "/usr/lib/pressure-vessel/from-host/libexec/steam-runtime-tools-0/pv-adverb"

#: Linux's open-file-description locks, the kind pressure-vessel's cleanup tests for (a plain
#: ``flock`` is not seen by it).
F_OFD_GETLK = getattr(fcntl, "F_OFD_GETLK", 36)
F_OFD_SETLK = getattr(fcntl, "F_OFD_SETLK", 37)

#: How long Nadare keeps its own lock after handing the tree to the game. ``pv-adverb`` takes
#: its lock once the sandbox has started; this covers the time in between.
_HOLD_SECONDS = 120.0

_PREPARE_TIMEOUT = 120.0
_SMOKE_TIMEOUT = 30.0

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class PrepareError(Exception):
    """pressure-vessel could not prepare a tree; the message is its own ``E:`` line."""


@dataclass
class Tree:
    """A prepared tree, ``<runtime>/var/tmp-XXXXXX``, and Nadare's read lock on it."""

    root: Path
    lock_fd: int | None = None
    _timer: threading.Timer | None = field(default=None, repr=False)

    @property
    def usr(self) -> Path:
        return self.root / "usr"

    @property
    def app(self) -> str:
        """``<tree>/app``, or empty: without 32-bit parts pressure-vessel makes none (measured)."""
        app = self.root / "app"
        return str(app) if app.is_dir() else ""

    def release(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self.lock_fd is not None:
            try:
                os.close(self.lock_fd)
            except OSError:
                pass
            self.lock_fd = None

    def release_later(self, seconds: float = _HOLD_SECONDS) -> None:
        """Drop Nadare's lock once the game's own (``pv-adverb``'s) is surely held."""
        if self.lock_fd is None:
            return
        timer = threading.Timer(seconds, self.release)
        timer.daemon = True
        self._timer = timer
        timer.start()


def wanted(config_data: Mapping[str, object] | None) -> bool:
    """Whether the player asked for the Steam Runtime in the Flatpak Sandbox (off by default)."""
    forced = os.environ.get(ENV_SWITCH, "").strip()
    if forced in ("0", "1"):
        return forced == "1"
    if not isinstance(config_data, Mapping):
        return False
    return bool(as_bool(config_data.get(CONFIG_KEY), False))


def _platform(runtime: Path) -> str | None:
    try:
        names = sorted(p.name for p in runtime.glob("steamrt4_platform_*") if p.is_dir())
    except OSError:
        return None
    return names[-1] if names else None


def _wrap_binary(runtime: Path) -> Path:
    return runtime / "pressure-vessel" / "bin" / "pressure-vessel-wrap"


def runtime_dir(base: Path | None = None) -> Path | None:
    """The steamrt4 folder umu downloaded into Nadare's data, if it has what is needed."""
    if base is None:
        from . import umu

        base = umu.runtime_base() / "umu" / "steamrt4"
    if not _wrap_binary(base).is_file() or _platform(base) is None:
        return None
    return base


#: Shown while Nadare's umu downloads the runtime for the Sandbox (one time, about 700 MB).
FETCH_NOTE = "Downloading the Steam Runtime for the Sandbox (one time, about 700 MB)…"


def fetch_runtime(
    *, emit=None, cancel=None, run: Callable[..., subprocess.CompletedProcess] | None = None
) -> Path | None:
    """The steamrt4 folder, copied or downloaded first when missing (#2399); ``None`` if not.

    The shared runtime is copied as on the umu path. Otherwise Nadare's umu downloads it with
    ``UMU_NO_PROTON=1 RUNTIMEPATH=steamrt4``: umu fetches and checks the runtime and starts only
    ``/bin/true`` in it, no Proton and no game. This runs in Nadare, outside the game's Sandbox.
    Stop (``Cancelled``) is passed on; any other failure gives ``None``.
    """
    from . import umu

    found = runtime_dir()
    if found is not None:
        return found
    umu._migrate_runtime(emit)
    found = runtime_dir()
    if found is not None:
        return found
    umu_run = umu.resolve("umu-run", allow_download=True, emit=emit, cancel=cancel)
    if umu_run is None:
        log.info("Sandbox: no umu to download the Steam Runtime with")
        return None
    env = process.child_environ()
    for key in ("PROTONPATH", "WINEPREFIX", "STEAM_COMPAT_DATA_PATH"):
        env.pop(key, None)
    env.update(
        {
            "UMU_FOLDERS_PATH": str(umu.runtime_base()),
            "UMU_NO_PROTON": "1",
            "RUNTIMEPATH": "steamrt4",
            "GAMEID": "umu-default",
        }
    )
    if emit is not None:
        from .events import Event

        emit(Event("step", FETCH_NOTE))
    try:
        done = (run or process.run)(
            umu.run_argv(umu_run, ["/bin/true"]),
            env=env,
            emit=emit,
            cancel=cancel,
            stream=False,
        )
    except OSError as exc:
        log.warning("Sandbox: the Steam Runtime download could not start: %s", exc)
        return None
    if done.returncode != 0:
        log.warning("Sandbox: the Steam Runtime download ended with code %s", done.returncode)
        return None
    return runtime_dir()


def prepare_argv(runtime: Path) -> list[str]:
    """The prepare command, as umu's ``run`` script names the runtime.

    ``--runtime`` is the platform folder (``files/`` inside it is a depot store, measured), and
    the variable dir sits next to it so the tree is hard links (14 MB) and not a 600 MB copy.
    """
    return [
        str(_wrap_binary(runtime)),
        "--only-prepare",
        "--copy-runtime",
        f"--runtime={_platform(runtime)}",
        f"--runtime-base={runtime}",
        f"--variable-dir={runtime / 'var'}",
        "--gc-runtimes",
        "--",
        "true",
    ]


def _trees(var: Path) -> set[Path]:
    try:
        return {p for p in var.glob("tmp-*") if p.is_dir()}
    except OSError:
        return set()


def _error_line(stderr: str) -> str:
    for line in stderr.splitlines():
        if ": E: " in line or line.startswith("E: "):
            return line.split("E: ", 1)[1].strip()
    return ""


def _read_lock(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        fcntl.fcntl(fd, F_OFD_SETLK, struct.pack("hhqqi", fcntl.F_RDLCK, 0, 0, 0, 0))
    except OSError:
        os.close(fd)
        raise
    return fd


def prepare(runtime: Path, *, run: Runner = subprocess.run) -> Tree:
    """Prepare a new tree and return it read-locked. Raises :class:`PrepareError`.

    Prepares are taken one at a time (a Nadare lock in the var dir), so the one new ``tmp-*``
    folder is this launch's, and it is locked before another prepare's cleanup can see it.
    """
    var = runtime / "var"
    try:
        var.mkdir(parents=True, exist_ok=True)
        guard = open(var / ".nadare-prepare.lock", "a")  # noqa: SIM115 - held below
    except OSError as exc:
        raise PrepareError(f"cannot use {var}: {exc.strerror or exc}") from exc
    with guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        before = _trees(var)
        env = {**process.child_environ(), "PRESSURE_VESSEL_ARCHITECTURES": ":".join(_ARCHES)}
        try:
            done = run(
                prepare_argv(runtime),
                capture_output=True,
                text=True,
                timeout=_PREPARE_TIMEOUT,
                env=env,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise PrepareError(str(exc)) from exc
        if done.returncode != 0:
            raise PrepareError(_error_line(done.stderr or "") or f"exit code {done.returncode}")
        new = sorted(_trees(var) - before, key=lambda p: p.stat().st_mtime)
        if not new:
            raise PrepareError("pressure-vessel made no new runtime tree")
        tree = Tree(new[-1])
        try:
            tree.lock_fd = _read_lock(tree.usr / ".ref")
        except OSError as exc:
            raise PrepareError(f"cannot lock the runtime tree: {exc.strerror or exc}") from exc
    return tree


def _jsons(host_ov: Path, sub: str) -> list[str]:
    top = host_ov / "share" / sub
    found: list[str] = []
    for root, dirs, files in os.walk(top):
        dirs.sort()
        rel = Path(root).relative_to(top)
        found += [
            str(Path(OV) / "share" / sub / rel / name)
            for name in sorted(files)
            if name.endswith(".json")
        ]
    return found


def derive_env(tree: Path) -> dict[str, str]:
    """The env pressure-vessel gives its child, worked out from the tree (paths as inside).

    Checked against the env pressure-vessel passed (AMD and NVIDIA): the same values, the Vulkan
    driver list in sorted order rather than pressure-vessel's (only the first GPU on a
    multi-GPU machine could differ).
    """
    # The tree is the sandbox's root: OV inside is <tree>/usr/lib/pressure-vessel/overrides.
    host_ov = Path(tree) / OV.lstrip("/")
    arches = [a for a in _ARCHES if (host_ov / "lib" / a).is_dir()]

    def libdirs(sub: str) -> str:
        return ":".join(
            f"{OV}/lib/{a}{sub}" for a in arches if (host_ov / "lib" / f"{a}{sub}").is_dir()
        )

    icds = ":".join(_jsons(host_ov, "vulkan/icd.d"))
    env = {
        "LD_LIBRARY_PATH": ":".join(f"{OV}/lib/{a}:{OV}/lib/{a}/aliases" for a in arches),
        "LIBGL_DRIVERS_PATH": libdirs("/dri"),
        "LIBVA_DRIVERS_PATH": libdirs("/dri"),
        "GBM_BACKENDS_PATH": libdirs("/gbm"),
        "VK_DRIVER_FILES": icds,
        "VK_ICD_FILENAMES": icds,
        "VK_IMPLICIT_LAYER_PATH": f"{OV}/share/vulkan/implicit_layer.d",
        "VK_LAYER_PATH": f"{OV}/share/vulkan/explicit_layer.d",
        "__EGL_VENDOR_LIBRARY_FILENAMES": ":".join(_jsons(host_ov, "glvnd/egl_vendor.d")),
        "PATH": "/usr/bin:/bin",
        "TZDIR": "/usr/share/zoneinfo",
        "XDG_DATA_DIRS": f"{OV}/share:/usr/local/share:/usr/share",
    }
    # NVIDIA's EGL platforms (Wayland, GBM, X11): pressure-vessel lists them (#2395, RTX 3060).
    platforms = _jsons(host_ov, "egl/egl_external_platform.d")
    if platforms:
        env["__EGL_EXTERNAL_PLATFORM_CONFIG_FILENAMES"] = ":".join(platforms)
    return {key: value for key, value in env.items() if value}


def spawn_flags(tree: Tree) -> list[str]:
    return [f"--usr-path={tree.usr}", f"--app-path={tree.app}"]


def child_prefix(uid: int | None = None) -> list[str]:
    """What the game command is started behind inside the sandbox.

    ``pv-adverb`` writes the ``ld.so.cache`` the tree's ``/etc`` links to (its folder must
    exist first) and the locales, and holds the read lock on the tree while the game runs.
    """
    ldso = f"/run/user/{os.getuid() if uid is None else uid}/pressure-vessel/ldso"
    return [
        "/bin/sh",
        "-c",
        'mkdir -p -- "$1"; shift; exec "$@"',
        "nadare-ldso",
        ldso,
        _ADVERB,
        "--prefix=/usr/lib/pressure-vessel/from-host",
        "--generate-locales",
        "--regenerate-ld.so-cache",
        ldso,
        f"--add-ld.so-path={OV}/lib/x86_64-linux-gnu",
        f"--add-ld.so-path={OV}/lib/i386-linux-gnu",
        f"--set-ld-library-path={OV}/lib/x86_64-linux-gnu/aliases:{OV}/lib/i386-linux-gnu/aliases",
        "--lock-file=/usr/.ref",
        "--",
    ]


def smoke(tree: Tree, spawn: str, *, run: Runner = subprocess.run) -> str | None:
    """Start ``/usr/bin/true`` in the tree, sealed: ``None`` if it ran, else why not (0.3 s)."""
    env = derive_env(tree.root)
    if not env.get("LD_LIBRARY_PATH"):
        return f"the runtime tree {tree.root} has no host libraries"
    argv = [
        spawn,
        "--sandbox",
        *spawn_flags(tree),
        *(f"--env={key}={value}" for key, value in env.items()),
        "/usr/bin/true",
    ]
    try:
        done = run(
            argv,
            capture_output=True,
            text=True,
            timeout=_SMOKE_TIMEOUT,
            env=process.child_environ(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the runtime check could not start: {exc}"
    if done.returncode != 0:
        tail = (done.stderr or "").strip().splitlines()[-1:] or [""]
        return f"the runtime check ended with code {done.returncode} {tail[0]}".strip()
    return None


def ready(
    runtime: Path | None, *, spawn: str, run: Runner = subprocess.run
) -> tuple[Tree | None, str | None]:
    """A checked, locked tree, or ``(None, reason)`` for the direct path."""
    if runtime is None:
        return None, "the Steam Runtime is not downloaded"
    try:
        tree = prepare(runtime, run=run)
    except PrepareError as exc:
        return None, f"pressure-vessel: {exc}"
    why = smoke(tree, spawn, run=run)
    if why:
        tree.release()
        return None, why
    return tree, None


__all__ = [
    "CONFIG_KEY",
    "ENV_SWITCH",
    "FETCH_NOTE",
    "OV",
    "PrepareError",
    "Tree",
    "child_prefix",
    "derive_env",
    "fetch_runtime",
    "prepare",
    "prepare_argv",
    "ready",
    "runtime_dir",
    "smoke",
    "spawn_flags",
    "wanted",
]
