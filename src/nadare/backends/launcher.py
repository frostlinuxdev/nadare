# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Games that only run through the publisher's own launcher (``launcher-<game>``).

Nadare downloads the publisher's installer, runs it in the game's Wine/Proton
prefix and then starts the installed launcher, which downloads and updates the
game itself. Everything is inherited from
:class:`~nadare.backends.winegame.WineGameBackend`'s installer path; this module
only supplies where the installer comes from and which hosts may serve it.

Without a pinned ``installer_sha256`` the installer is only accepted from the
publisher's own hosts, and redirects must stay on them.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
import subprocess
import urllib.parse
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from ..core import (
    atomicfile,
    graphics,
    mangohud,
    monitors,
    process,
)
from ..core.backends import (
    LAUNCH_PREFIX,
    PREFIX_HELP,
    BackendUnsupported,
    Option,
)
from ..core.sandboxed import SANDBOX_EXEMPTION_OPTIONS
from ..core.trayidle import HiddenWindowWatch as HiddenWindowWatch
from .wine import scan_pids as scan_pids
from .wine import stream as stream
from .winegame import WineGameBackend

log = logging.getLogger(__name__)

#: The silent downloader still opens its window. This small Windows program (source in
#: ``core/shim_src/quiet_start.c``, built with mingw-w64) starts it hidden and keeps hiding the
#: windows it opens until it exits. It is used only when it matches the pins; a test keeps the
#: pins in step with the source.
QUIET_NAME = "nadare_quiet_start.exe"
QUIET_PREBUILT = Path(__file__).resolve().parents[1] / "assets" / "nikke_quiet_start.exe"
QUIET_PREBUILT_SHA256 = "2574d409d3974368a10c14851664fa65207fb4d709edf822ca0891a8697b5e4e"
QUIET_SOURCE_SHA256 = "f5224e12ed14fe977e96b94e0182af3867b3c8307eac1fec0354bcaac49888e0"


def _stage_quiet_helper(folder: Path) -> Path | None:
    """Copy the pinned helper into ``folder``; ``None`` when it is missing or does not match."""
    try:
        data = QUIET_PREBUILT.read_bytes()
        if hashlib.sha256(data).hexdigest() != QUIET_PREBUILT_SHA256:
            return None
        target = folder / QUIET_NAME
        atomicfile.write(target, data)
    except OSError:
        return None
    return target


#: About what the silent NIKKE launcher install writes (#1000): the scale for its progress bar.
_SILENT_LAUNCHER_BYTES = 700 * 10**6

#: What Nadare fetches itself for NIKKE: the launcher and the game program.
NIKKE_LAUNCHER_BYTES = 400 * 10**6
NIKKE_GAME_CLIENT_BYTES = int(1.1 * 10**9)
NIKKE_INSTALL_BYTES = NIKKE_LAUNCHER_BYTES + NIKKE_GAME_CLIENT_BYTES
#: What NIKKE's own launcher then downloads for the game itself.
NIKKE_GAME_RESOURCES_BYTES = 23 * 10**9
#: How often the launcher folder is measured while the hidden downloader runs.
_SILENT_POLL_SECONDS = 2.0


def _folder_bytes(root: Path, limit: int = 50_000) -> int:
    """Bytes of the plain files under ``root``; links are not followed, ``limit`` entries max."""
    total = seen = 0
    pending = [root]
    while pending and seen < limit:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    seen += 1
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return total


def _file_key(path: Path) -> tuple[int, int] | None:
    """Size and mtime of ``path``; ``None`` when it does not exist."""
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def _non_empty(path: Path) -> bool:
    """``path`` is a file with something in it (a killed sign-in leaves an empty one)."""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _newer(path: Path, than: Path) -> bool:
    """``path`` exists and was written after ``than`` (or ``than`` is missing)."""
    try:
        mine = path.stat().st_mtime_ns
    except OSError:
        return False
    try:
        return mine > than.stat().st_mtime_ns
    except OSError:
        return True


class SilentInstallUnavailable(Exception):
    """The silent install cannot be used here; the installer window is the way instead."""


@dataclasses.dataclass(frozen=True)
class _MissingClientFile:
    """A launcherless game's own file that Verify/Repair report as missing or damaged."""

    path: str


#: Unpacking a 20 MB installer takes seconds; anything past this is stuck.
EXTRACT_TIMEOUT = 120


def _extract_nsis(
    sevenz: str, installer: Path, outdir: Path, run: Callable[..., Any] = subprocess.run
) -> None:
    """Unpack an NSIS installer with 7-Zip (the miniloader is an NSIS wrapper)."""
    try:
        outdir.mkdir(parents=True, exist_ok=True)
        result = run(
            [sevenz, "x", "-tNsis", "-y", f"-o{outdir}", str(installer)],
            env=process.child_environ(),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=EXTRACT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise SilentInstallUnavailable(f"unpacking {installer.name} took too long") from exc
    except OSError as exc:
        raise SilentInstallUnavailable(f"cannot unpack {installer.name}: {exc}") from exc
    if result.returncode != 0:
        raise SilentInstallUnavailable(
            f"cannot unpack {installer.name} with {sevenz}: {str(result.stderr).strip()}"
        )


def _find_inner_loader(folder: Path) -> Path:
    """The downloader inside an unpacked miniloader (its name has changed between versions)."""
    try:
        found = next(
            (
                p
                for p in sorted(folder.glob("*.exe"))
                if p.is_file() and "miniloader" in p.name.lower()
            ),
            None,
        )
    except OSError:
        found = None
    if found is None:
        raise SilentInstallUnavailable("the installer does not contain the downloader")
    return found


def _wine_user_dir(prefix: Path) -> Path:
    users = prefix / "drive_c" / "users"
    if users.is_symlink():
        return prefix / "drive_c" / "nadare"  # never install outside the prefix
    proton = users / "steamuser"
    if proton.is_dir() and not proton.is_symlink():
        return proton
    try:
        other = next(
            p
            for p in sorted(users.iterdir())
            if p.is_dir() and not p.is_symlink() and p.name != "Public"
        )
    except (OSError, StopIteration):
        return prefix / "drive_c" / "nadare"
    return other


class LauncherBackend(WineGameBackend):
    """Base for publisher launcher backends."""

    kind = "launcher"
    supports_secure_mode = True
    #: Each game below sets its own; this is only a fallback for a new launcher kind.
    install_size_hint = 100 * 1024**3
    unofficial_notice = True
    news_source = None
    official_media = False
    #: No public "latest installer" API: the pinned default is used unless the
    #: profile overrides ``installer_url``.
    installer_api = None
    #: Hosts (and their subdomains) an unpinned installer may come from.
    trusted_hosts: tuple[str, ...] = ()

    options = (
        Option("prefix", "Wine prefix", "path_dir", PREFIX_HELP),
        Option("install_dir", "Game folder", "path_dir", "Where the launcher lives."),
        Option("exe_name", "Launcher executable", "text", advanced=True),
        Option(
            "runner",
            "Runner",
            "runner",
            "Proton build/tag; empty uses the tested DW-Proton (downloaded once).",
        ),
        Option(
            "renderer",
            "Renderer",
            "choice",
            graphics.RENDERER_HELP,
            default="auto",
            choices=graphics.RENDERER_CHOICES,
        ),
        Option(
            "display",
            "Display backend",
            "choice",
            "Wayland is the default. X11 (XWayland) can help if the window misbehaves.",
            default="auto",
            choices=(
                ("Auto (Wayland)", "auto"),
                ("Wayland", "wayland"),
                ("X11 (XWayland)", "x11"),
            ),
        ),
        Option("installer_url", "Installer URL", "text", advanced=True),
        Option(
            "installer_sha256",
            "Installer SHA-256",
            "text",
            "Expected SHA-256 of the installer .exe (optional; pins the bytes).",
            advanced=True,
        ),
        Option("installer_args", "Installer arguments", "args", advanced=True),
        Option("launch_args", "Launch arguments", "args"),
        LAUNCH_PREFIX,
        Option(
            "secure_mode",
            "Sandbox",
            "bool",
            "Hides your home folder from the launcher and the game (needs bubblewrap). They can "
            "still use the network. The launcher may fail to update itself. See "
            "docs/SECURE-MODE.md.",
            default=True,
        ),
        Option("wine_binary", "Wine binary", "path_file", advanced=True),
        Option("umu_binary", "umu-run binary", "path_file", advanced=True),
        Option(
            "stop_grace_seconds",
            "Stop grace (seconds)",
            "int",
            "How long Stop asks the game to close before it is forced; 0 skips the request. "
            "Only for the games Nadare launches itself.",
            default=8,
            advanced=True,
        ),
        Option("extra_env", "Environment", "env", "One KEY=VALUE per line.", advanced=True),
        monitors.OPTION,
        mangohud.OPTION,
        Option("process_match", "Process match", "text", advanced=True),
        *SANDBOX_EXEMPTION_OPTIONS,
    )

    def direct_mode(self) -> bool:
        return False

    def _installer_host_trusted(self, url: str) -> bool:
        parsed = urllib.parse.urlparse(str(url))
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(
            host == h or host.endswith("." + h) for h in self.trusted_hosts
        )

    def login(self) -> None:
        raise BackendUnsupported(
            f"{self.display_name} logs in inside its own launcher; there is no separate login step"
        )


def _subdir(root: str, name: str) -> Path:
    return Path(root) / name


#: NIKKE programs that are only the tray launcher and its helpers. Anything else in the prefix
#: (the game, updaters, crash handlers) counts as busy and keeps the launcher alive.
_NIKKE_IDLE_EXES = frozenset(
    {
        "nikke_launcher.exe",
        "tbs_browser.exe",
        "intl_service.exe",
        "intlwebviewhelper.exe",
        "wineserver.exe",
        "services.exe",
        "winedevice.exe",
        "plugplay.exe",
        "svchost.exe",
        "rpcss.exe",
        "explorer.exe",
        "csrss.exe",
        "lsass.exe",
        "tabtip.exe",
        "xalia.exe",
        "conhost.exe",
        "start.exe",
        "umu.exe",
        "wineboot.exe",
    }
)


#: What the launcher starts besides itself (its embedded browser and its webview helper).
#: ``intl_service.exe`` is left out: a launcherless run starts it too, so on its own it does
#: not say the launcher is up.
_NIKKE_LAUNCHER_HELPERS = frozenset({"tbs_browser.exe", "intlwebviewhelper.exe"})


def _exe_basename(value: str) -> str:
    """The lower-cased file name of a Windows or Unix path."""
    return str(value).replace("\\", "/").rsplit("/", 1)[-1].lower()


def nikke_busy(argv0s: Iterable[str]) -> bool:
    """Whether any ``.exe`` in the prefix is more than the tray launcher and Wine itself."""
    for argv0 in argv0s:
        name = _exe_basename(argv0)
        if name.endswith(".exe") and name not in _NIKKE_IDLE_EXES:
            return True
    return False


def _x11_by_default(options: tuple[Option, ...]) -> tuple[Option, ...]:
    """``options`` with the Display backend saying that "auto" means X11 for this game."""
    out = []
    for option in options:
        if option.key == "display":
            choices = tuple(
                ("Auto (X11 with the launcher)" if value == "auto" else text, value)
                for text, value in option.choices
            )
            option = dataclasses.replace(
                option,
                help=(
                    "Auto runs the NIKKE launcher and its sign-in on X11 (XWayland): they do not "
                    "work on native Wayland. When the game starts without the launcher, Auto "
                    "runs the game itself on Wayland. Pick X11 or Wayland to use one for all."
                ),
                choices=choices,
            )
        out.append(option)
    return tuple(out)


#: A NIKKE launcher this old with no window was closed to the tray (it opens in a few seconds).
TRAY_HINT_AFTER_SECONDS = 20.0

#: How long a Play waits for an idle tray launcher it stopped to be gone.
_LAUNCHER_STOP_WAIT = 15.0


#: The record the launcher sync keeps of what it installed (``nikke_source.install_launcher``).
LAUNCHER_LEDGER = "nikke-launcher"


def __getattr__(name: str):
    """Keep the original backend import without a circular class import (#2322)."""
    if name in {
        "NikkeBackend", "nikke_sail", "nikke_source", "paths", "railrepo", "threading",
        "time", "x11windows",
    }:
        from .launcher_parts import nikke_backend

        return getattr(nikke_backend, name)
    raise AttributeError(name)


__all__ = ["LauncherBackend"]
