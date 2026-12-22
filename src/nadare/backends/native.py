# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Native games: the publisher's own Linux build, run straight from its file (``native-<game>``).

The first one is osu!(lazer), which ships a single Linux AppImage and updates itself, so
Nadare only downloads the file, checks the checksum GitHub publishes for it, makes it
executable and starts it. There is no Wine prefix, no runner and no Sandbox. The version shown
is the one the AppImage itself declares (``usr/bin/sq.version``), so it stays right after the
game replaces its own file.

Profile keys (top level or under ``extra``):

``install_dir``
    the game folder's ``install/`` folder, where ``osu.AppImage`` goes.
``process_match``
    substring used to detect/stop the running game (rarely needed).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import time
from pathlib import Path

from ..core import (
    atomicfile,
    diskspace,
    download,
    fstype,
    graphics,
    launchenv,
    process,
    sandbox,
    sources,
    squashfs,
    storage,
)
from ..core.backends import BackendError, GameBackend, Option, Status
from ..core.config import profile_value
from ..core.directdl import DirectError
from ..core.events import Cancelled, Event, mask
from ..core.runners import github_asset_host_allowed
from ..core.sources import osu as osu_source
from .steam import host_stop
from .wine import (
    GamePidsMixin,
    ProcessQuery,
    appimage_argv_target,
    path_option,
    profile_setting,
    same_path,
    scan_pids,
    stop_pids,
    stream,
)

#: The file osu!(lazer) ships for Linux.
APPIMAGE_NAME = osu_source.ASSET_NAME
#: The program the AppImage starts from its mount; it is what a running game looks like.
INNER_NAME = "osu!"
#: Host FUSE device; when absent outside Flatpak, osu! runs extracted (#2127).
_FUSE_DEVICE = Path("/dev/fuse")
#: Quick non-zero exit window for diagnosing a FUSE mount failure (#2127).
_FUSE_FAIL_WINDOW = 10.0
_FUSE_ERROR_RE = re.compile(r"fuse", re.IGNORECASE)
#: osu!'s updater (Velopack) says this when it ends the game and starts the new version (#2127).
_RESTART_RE = re.compile(r"\bRestart:\s*true\b", re.IGNORECASE)
#: How long the restarted game has to appear: Velopack waits up to 60 s for the old one.
RESTART_APPEAR_TIMEOUT = 90.0
APPEAR_POLL = 1.0
RUNNING_POLL = 2.0
#: Empty polls in a row before the game counts as closed (a second restart has a short gap).
GONE_POLLS = 2
_sleep = time.sleep
_monotonic = time.monotonic
_host_run = subprocess.run
#: Lists the host processes whose ``APPIMAGE`` or argv names ``$1``, as ``pid<TAB>argv…``.
#: The path is an argument, never part of the script. grep -z reads NUL-separated entries.
_HOST_SCAN = (
    'for f in $( { grep -lzxF -- "APPIMAGE=$1" /proc/[0-9]*/environ; '
    'grep -lzxF -- "$1" /proc/[0-9]*/cmdline; } 2>/dev/null | sort -u ); do '
    'd=${f%/*}; printf "%s\\t" "${d#/proc/}"; '
    "tr '\\0' '\\t' < \"$d/cmdline\" 2>/dev/null | head -c 4096; echo; done; exit 0"
)


class OsuBackend(GamePidsMixin, GameBackend):
    """osu!(lazer) from its official AppImage: one file, no Wine."""

    kind = "native-osu"
    #: osu!(lazer) updates itself when it closes, as Steam games do: Nadare does not fight it.
    supports_update = False
    #: Update and Repair are the game's own job; the page says so on both buttons.
    self_updates = True
    uses_wine_prefix = False
    supports_secure_mode = False
    #: About 183 MiB; the release names the exact figure, this is for the Store and disk check.
    install_size_hint = 192_000_000
    download_size_hint = 192_000_000

    page_notice = (
        "The official osu!(lazer) Linux build, installed from its own releases on GitHub. "
        "The game updates itself when it closes; Nadare does not manage its version.",
        "https://osu.ppy.sh/home/download",
        "Official download page",
    )
    #: The game keeps beatmaps, replays and skins in its own data folder, not in the game
    #: folder Nadare made; Uninstall must say that plainly (see the removal dialog).
    removal_note = (
        "osu! keeps your beatmaps, replays and settings in ~/.local/share/osu, "
        "which Nadare never touches. Uninstalling leaves them in place."
    )

    options = (Option("install_dir", "Game folder", "path_dir", "Where osu! is installed."),)

    # ---- paths -------------------------------------------------------------
    def install_dir(self) -> Path:
        """The folder the AppImage lives in (the game folder's ``install/`` folder)."""
        configured = path_option(profile_setting(self.ctx.profile, "install_dir"))
        if configured is not None:
            return configured
        return self.ctx.data_path() / "install"

    def appimage(self) -> Path:
        """The AppImage Nadare installs, whether or not it is there yet."""
        return self.install_dir() / APPIMAGE_NAME

    def _require_appimage(self) -> Path:
        path = self.appimage()
        if not path.is_file():
            raise BackendError("osu! is not installed")
        if not os.access(path, os.X_OK):
            raise BackendError("osu! is not executable; install it again")
        return path

    def _patterns(self) -> ProcessQuery:
        """What a running osu! looks like: the AppImage, or the program it starts from its mount."""
        extra = profile_setting(self.ctx.profile, "process_match")
        # Not by name or bare args: the player may run their own copy of osu! or a tool
        # mentioning the file path, and none of those are Nadare's to report or stop (#2127).
        path = str(self.appimage())
        return ProcessQuery(
            appimage=path, appimage_inner=INNER_NAME, match=str(extra) if extra else ""
        )

    def _host_pids(self) -> list[int]:
        """Inside the Flatpak: the game among the host's processes (#2127).

        The game runs on the host; after its updater restarts it, nothing of it is left in
        the sandbox. Same rule as :meth:`_patterns`: the inner program or the AppImage
        itself, never ``--appimage-extract``. Never raises: a failed listing finds nothing.
        """
        path = str(self.appimage())
        argv = ["flatpak-spawn", "--host", "sh", "-c", _HOST_SCAN, "sh", path]
        try:
            result = _host_run(
                argv,
                env=process.child_environ(),
                capture_output=True,
                text=True,
                errors="surrogateescape",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return []
        pids: set[int] = set()
        for line in (result.stdout or "").splitlines():
            pid_text, _, rest = line.partition("\t")
            if not pid_text.isdigit():
                continue
            parts = [part for part in rest.split("\t") if part]
            if not parts:
                continue
            target, args = appimage_argv_target(parts)
            if "--appimage-extract" in args:
                continue
            if os.path.basename(parts[0]) == INNER_NAME or same_path(target, path):
                pids.add(int(pid_text))
        return sorted(pids)

    def _pids(self) -> list[int]:
        """The game's processes: in the sandbox, and on the host when Nadare is a Flatpak."""
        pids = list(scan_pids(self._patterns()))
        if sandbox.in_flatpak():
            pids.extend(pid for pid in self._host_pids() if pid not in pids)
        return pids

    def game_pids(self):
        return lambda: self._pids()

    def game_processes(self):
        return lambda: bool(self._pids())

    # ---- version -----------------------------------------------------------
    def _version_cache(self) -> Path:
        return self.install_dir() / ".osu-version.json"

    def installed_version(self) -> str | None:
        """The version the AppImage declares, read once per file; ``None`` when unreadable."""
        path = self.appimage()
        try:
            info = path.stat()
        except OSError:
            return None
        key = [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        cache = self._version_cache()
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if saved.get("key") == key and saved.get("version"):
                return str(saved["version"])
        except (OSError, ValueError, AttributeError):
            pass
        version = _read_appimage_version(path)
        if version:
            try:
                atomicfile.write(
                    cache,
                    json.dumps({"key": key, "version": version}),
                    make_parent=True,
                )
            except OSError:
                pass
        return version

    def _storage_problem(self) -> storage.StorageProblem | None:
        return storage.check_profile_storage(
            self.ctx.profile,
            install_dir=self.install_dir(),
            profile_name=self.ctx.name,
            data_dir=self.ctx.data_path(),
        )

    def _require_storage(self) -> None:
        problem = self._storage_problem()
        if problem is not None:
            raise BackendError(problem.message)

    # ---- contract ----------------------------------------------------------
    def status(self) -> Status:
        problem = self._storage_problem()
        if problem is not None:
            return storage.missing_status(problem)
        data: dict[str, object] = {"can_install": True, "can_update": False}
        path = self.appimage()
        if not path.is_file():
            return Status(state="not_installed", data=data)
        pids = self._pids()
        data.update({"path": str(path), "pids": pids})
        return Status(
            state="running" if pids else "installed",
            version=self.installed_version(),
            running=bool(pids),
            data=data,
        )

    def install(self) -> None:
        self.ctx.cancel.raise_if_cancelled()
        self._require_storage()
        if self._pids():
            raise BackendError("osu! is running; stop it before installing again")
        try:
            fstype.check_writable(self.install_dir())
            release = self._fetch_appimage()
        except (DirectError, download.DownloadError, OSError) as exc:
            # A lookup, download or file error is a failed install, not a crash (#2322 arch 11).
            raise BackendError(f"osu! could not be installed: {exc}") from exc
        self.info(f"osu! {release.version} is installed")

    def _fetch_appimage(self) -> osu_source.Release:
        """Look up the current release and download its AppImage, made executable."""
        with sources.fetch_cancel(self.ctx.cancel):
            release = osu_source.resolve()
        destination = self.appimage()
        self.ctx.emit(Event("step", f"Downloading osu! {release.version}"))
        diskspace.check_space(destination.parent, release.size)
        destination.parent.mkdir(parents=True, exist_ok=True)
        download.download(
            release.url,
            destination,
            expected_sha256=release.sha256,
            expected_size=release.size,
            emit=self.ctx.emit,
            cancel=self.ctx.cancel,
            redirect_allowed=github_asset_host_allowed,
        )
        mode = destination.stat().st_mode
        destination.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return release

    def update(self) -> None:
        raise BackendError(
            "Nadare does not update osu!: the game downloads its own updates when it closes"
        )

    def launch(self) -> int:
        self.ctx.cancel.raise_if_cancelled()
        self._require_storage()
        path = self._require_appimage()
        env = process.drop_secret_env(launchenv.inherit(os.environ, self.ctx.profile))
        configured = profile_value(self.ctx.profile, "extra_env")
        extra_overrides = {"DISABLE_LSFGVK": "1"}
        process.apply_extra_env(
            extra_overrides, configured if isinstance(configured, dict) else None
        )
        env.update(extra_overrides)
        self.info(graphics.implicit_layer_summary(env))
        in_flatpak = sandbox.in_flatpak()
        if "APPIMAGE_EXTRACT_AND_RUN" not in env and not in_flatpak and not _FUSE_DEVICE.exists():
            env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
        # Inside Nadare's Flatpak there is no /dev/fuse, so the AppImage runs on the host.
        # Forward only explicit overrides (never Flatpak's XDG_* dirs, so osu! keeps using
        # the host ~/.local/share/osu) (#2127).
        host_env = dict(extra_overrides)
        if "APPIMAGE_EXTRACT_AND_RUN" in env:
            host_env["APPIMAGE_EXTRACT_AND_RUN"] = env["APPIMAGE_EXTRACT_AND_RUN"]
        argv = sandbox.host_argv([str(path)], env=host_env or None, cwd=str(path.parent))
        self.ctx.emit(Event("step", "osu!: starting the game"))
        self.info("exec: " + " ".join(shlex.quote(part) for part in argv))
        saw_fuse_error = False
        restarting = False

        def on_line(line: str) -> None:
            nonlocal saw_fuse_error, restarting
            if _FUSE_ERROR_RE.search(line):
                saw_fuse_error = True
            if _RESTART_RE.search(line):
                restarting = True
            self.info(mask(line))

        started = time.monotonic()
        rc = stream(
            argv,
            env,
            on_line=on_line,
            cancel=self.ctx.cancel,
            stop_wine=False,
            cwd=str(path.parent),
        )
        if rc != 0 and saw_fuse_error and (time.monotonic() - started) < _FUSE_FAIL_WINDOW:
            raise BackendError(
                "osu! could not start because FUSE is unavailable. "
                "Install FUSE (fusermount) or set APPIMAGE_EXTRACT_AND_RUN=1."
            )
        if rc == 0:
            self._wait_for_game(restarting)
        return rc

    def _wait_for_game(self, restarting: bool) -> None:
        """Keep the launch open while the game runs on after the process Nadare started.

        osu!'s updater ends the game, swaps the AppImage and starts the new version itself;
        the process Nadare started is gone by then. Playtime, the running state and Stop
        follow the restarted game until it closes (#2127).
        """
        try:
            if restarting:
                deadline = _monotonic() + RESTART_APPEAR_TIMEOUT
                while not self._pids():
                    if _monotonic() >= deadline:
                        self.info("osu! did not come back after its update")
                        return
                    self.ctx.cancel.raise_if_cancelled()
                    _sleep(APPEAR_POLL)
                self.info("osu! restarted after its update")
            elif not self._pids():
                return
            misses = 0
            while misses < GONE_POLLS:
                self.ctx.cancel.raise_if_cancelled()
                _sleep(RUNNING_POLL)
                misses = 0 if self._pids() else misses + 1
        except Cancelled:
            self.stop()
            raise

    def stop(self) -> None:
        pids = scan_pids(self._patterns())
        host = self._host_pids() if sandbox.in_flatpak() else []
        if pids:
            self.info(f"stopping {len(pids)} process(es): {pids}")
            stop_pids(pids)
        if host:
            self.info(f"stopping {len(host)} host process(es): {host}")
            host_stop(host)
        if not pids and not host:
            self.info("osu! is not running")

    def verify(self, quick: bool = False) -> dict:
        """Only that the file is there and executable.

        osu!(lazer) replaces its own AppImage when it updates, so a stored checksum would
        call a healthy install damaged; the checksum is checked once, at install time.
        """
        path = self.appimage()
        if not path.is_file():
            return {"verified": False, "message": "osu! is not installed"}
        if not path.stat().st_mode & stat.S_IXUSR:
            return {"verified": False, "message": "osu! is not executable; install it again"}
        return {"verified": True, "message": "osu! updates itself; Nadare does not check its files"}


#: Where a Velopack-built AppImage keeps its package manifest, version included.
_VERSION_MEMBER = "usr/bin/sq.version"
_VERSION_RE = re.compile(r"<version>\s*([^<\s]{1,64})\s*</version>")


def _read_appimage_version(appimage: Path) -> str | None:
    """Read ``usr/bin/sq.version`` from ``appimage``'s payload; ``None`` when unreadable.

    Nothing is run: asking the AppImage (``--appimage-extract``) ran its code from a status
    check, before Play and outside the Sandbox (#2322 security 8).
    """
    try:
        raw = squashfs.read_member(appimage, _VERSION_MEMBER)
    except (squashfs.SquashfsError, OSError):  # a read error too: status never raises
        return None
    match = _VERSION_RE.search(raw.decode("utf-8", errors="replace"))
    return match.group(1) if match else None


__all__ = ["APPIMAGE_NAME", "INNER_NAME", "OsuBackend"]
