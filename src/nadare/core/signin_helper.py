# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The one-click sign-in window (:mod:`nadare.signin`): find it, fetch it, run it.

The helper needs a web engine, which Nadare does not ship, so a packaged Nadare downloads it
the first time a game that needs it signs in, after asking (today Mongil, through Netmarble).
The download is pinned by :data:`PIN`: a Nadare release names the one helper build it works
with, and its hash is part of Nadare's own signed code. One copy is kept, under the data
folder; a newer pin replaces it.

Most desktops need no download at all: when the system has WebKitGTK and PyGObject, the
window runs on the system's Python with that engine (:mod:`nadare.signin.webkit`). SteamOS
and Nadare's Flatpak have neither, so they use the download.

A source install that already has the web engine (``PyQt6-WebEngine``) runs its own copy.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import logging
import os
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import download, ownerlease, paths, sandbox, selfupdate
from .events import Cancel, Cancelled

log = logging.getLogger(__name__)

EXECUTABLE = "nadare-signin"
#: Written next to the program after a verified install: the archive's SHA-256.
MARKER = ".nadare-pin"
#: The same 15 minutes the paste-back sign-in waits.
TIMEOUT = 15 * 60.0
_MAX_MEMBERS = 20_000
_MAX_UNPACKED = 1024 * 1024 * 1024


@dataclass(frozen=True)
class Pin:
    version: str
    url: str
    sha256: str
    size: int

    @property
    def published(self) -> bool:
        return bool(self.url and self.sha256)


#: The helper build this Nadare works with (b29: built from 079f712d on Ubuntu 22.04). Where the
#: system has no WebKitGTK (Steam Deck, the Flatpak) this is what the one-click window downloads.
PIN = Pin(
    version="1",
    url=(
        "https://github.com/frostlinuxdev/nadare-extras/releases/download/"
        "webview-1/nadare-webview-1-x86_64.tar.gz"
    ),
    sha256="473a1de30f7e663a15b2c2cc8fc64ed9078d858bd6b597c508506c81c613a3de",
    size=159873637,
)


#: Settings key holding the user's answer to the download offer: "download" or "paste".
CHOICE_KEY = "signin_window"
#: Answers given for a sign-in that has not worked yet, by profile. Kept out of the settings, so
#: that no save writes one down before its sign-in succeeded (#2573).
_answers: dict[str, str] = {}


def answer_once(profile: str, choice: str) -> None:
    """Use ``choice`` for ``profile``'s next sign-in only."""
    _answers[profile] = choice


def take_answer(profile: str) -> str | None:
    """The answer given for ``profile``'s sign-in, which is over now."""
    return _answers.pop(profile, None)


def offer_needed(settings: dict, pin: Pin | None = None) -> bool:
    """Whether to ask before a sign-in: there is a helper to fetch and no answer yet."""
    pin = pin or PIN
    if not pin.published or settings.get(CHOICE_KEY) in ("download", "paste"):
        return False
    return command(pin) is None


def wanted(settings: dict, pin: Pin | None = None, *, profile: str = "") -> bool:
    """The user said yes to the download (and this Nadare has one to fetch)."""
    pin = pin or PIN
    return pin.published and (_answers.get(profile) or settings.get(CHOICE_KEY)) == "download"


class HelperError(Exception):
    """The helper could not be fetched, or did not sign in."""


class HelperClosed(HelperError):
    """The user closed the sign-in window."""


class HelperTimeout(HelperError):
    """The sign-in was not finished in time."""


def root() -> Path:
    return paths.data_dir() / "helpers" / "signin"


def install_dir(pin: Pin | None = None) -> Path:
    pin = pin or PIN
    return root() / pin.version


def _module_available() -> bool:
    if getattr(sys, "frozen", False):
        return False  # a packaged Nadare's interpreter cannot run ``-m``
    try:
        return importlib.util.find_spec("PyQt6.QtWebEngineWidgets") is not None
    except (ImportError, ValueError):
        return False


# ---- the desktop's own web engine -----------------------------------------------------------
#: Everything :mod:`nadare.signin.webkit` imports from Nadare. A packaged Nadare ships these as
#: plain files under :data:`SOURCE_DIR`, since its own modules are not files the system Python
#: could import (``packaging/nadare.spec`` lists them too; a test keeps the two in step).
SYSTEM_WINDOW_SOURCES = (
    "nadare/__init__.py",
    "nadare/core/__init__.py",
    "nadare/core/atomicfile.py",
    "nadare/core/events.py",
    "nadare/core/netmarble.py",
    "nadare/signin/__init__.py",
    "nadare/signin/bridge.py",
    "nadare/signin/loopback.py",
    "nadare/signin/webkit.py",
)
SOURCE_DIR = "signin-src"
#: Started as ``python3 -I -c BOOT <folder holding the sources>``.
BOOT = (
    "import runpy, sys; sys.path.insert(0, sys.argv[1]); "
    "runpy.run_module('nadare.signin.webkit', run_name='__main__', alter_sys=True)"
)
_PROBE = (
    "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('WebKit2', '4.1'); "
    "from gi.repository import WebKit2; print('ok')"
)
_PROBE_TIMEOUT = 10.0


def _system_python() -> str | None:
    """The distribution's own Python (never a packaged Nadare's, which cannot load GTK)."""
    for path in ("/usr/bin/python3",):
        if os.access(path, os.X_OK):
            return path
    return None


def _source_root() -> Path | None:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", "")) / SOURCE_DIR
    else:
        base = Path(__file__).resolve().parents[2]
    if all((base / rel).is_file() for rel in SYSTEM_WINDOW_SOURCES):
        return base
    return None


def _probe(python: str) -> bool:
    """Whether ``python`` can load GTK 3 and WebKitGTK 4.1 (without opening anything)."""
    try:
        out = subprocess.run(
            [python, "-I", "-c", _PROBE],
            env=_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    lines = out.stdout.strip().splitlines()  # GTK and drivers may print before the answer
    return out.returncode == 0 and bool(lines) and lines[-1].strip() == "ok"


@functools.cache
def system_window() -> list[str] | None:
    """How to start the window on the desktop's own web engine, or ``None`` without one.
    Looked up once per run; the answer only changes when packages are installed."""
    if sandbox.in_flatpak():
        return None  # the sandbox sees the runtime, not the system, and the runtime has none
    python = _system_python()
    source = _source_root()
    if python is None or source is None or not _probe(python):
        return None
    return [python, "-I", "-c", BOOT, str(source)]


def is_installed(pin: Pin | None = None) -> bool:
    pin = pin or PIN
    where = install_dir(pin)
    try:
        recorded = (where / MARKER).read_text().strip()
    except OSError:
        return False
    exe = where / EXECUTABLE
    return bool(pin.sha256) and recorded == pin.sha256.lower() and exe.is_file()


def command(pin: Pin | None = None) -> list[str] | None:
    """How to start the helper, or ``None`` when it would have to be downloaded first."""
    pin = pin or PIN
    if _module_available():
        return [sys.executable, "-m", "nadare.signin"]
    desktop = system_window()
    if desktop is not None:
        return desktop
    if is_installed(pin):
        return [str(install_dir(pin) / EXECUTABLE)]
    return None


def size_on_disk() -> int:
    total = 0
    base = root()
    if not base.exists():
        return 0
    for dirpath, _dirs, files in os.walk(base):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def remove() -> int:
    """Delete every downloaded copy; returns the bytes freed."""
    freed = size_on_disk()
    shutil.rmtree(root(), ignore_errors=True)
    return freed if not root().exists() else 0


# ---- install ---------------------------------------------------------------------------------
def install(pin: Pin | None = None, *, emit=None, cancel: Cancel | None = None) -> Path:
    """Download, check and unpack the pinned helper; returns its folder."""
    pin = pin or PIN
    if not pin.published:
        raise HelperError("the one-click sign-in is not available for this version of Nadare")
    if not selfupdate.download_host_allowed(pin.url):
        raise HelperError("the sign-in helper is not hosted where Nadare expects it")
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".install-", dir=base))
    lease: ownerlease.Lease | None = None
    try:
        lease = ownerlease.take(work)  # a start-up tidy-up leaves a running install alone
        archive = work / "helper.tar.gz"
        try:
            download.download(
                pin.url,
                archive,
                expected_sha256=pin.sha256.lower(),
                expected_size=pin.size or None,
                redirect_allowed=selfupdate.download_host_allowed,
                emit=emit,
                cancel=cancel,
                resume=False,
            )
        except download.IntegrityError as exc:
            raise HelperError(
                "the sign-in helper does not match its checksum, so it was not installed"
            ) from exc
        except download.DownloadError as exc:
            raise HelperError(f"the sign-in helper could not be downloaded ({exc})") from exc
        unpacked = work / "tree"
        _unpack(archive, unpacked, cancel)
        program = unpacked / EXECUTABLE / EXECUTABLE
        if not program.is_file():
            raise HelperError("the sign-in helper has an unexpected layout")
        program.chmod(0o755)
        (unpacked / EXECUTABLE / MARKER).write_text(pin.sha256.lower() + "\n")
        dest = install_dir(pin)
        if dest.exists():
            shutil.rmtree(dest)
        os.replace(unpacked / EXECUTABLE, dest)
    finally:
        if lease is not None:
            lease.release()
        shutil.rmtree(work, ignore_errors=True)
    # Older helpers go; only folders an install marked as a helper, nothing else in here (#2004).
    for other in base.iterdir():
        if (
            other != dest
            and not other.is_symlink()
            and other.is_dir()
            and (other / MARKER).is_file()
        ):
            shutil.rmtree(other, ignore_errors=True)
    log.info("sign-in helper %s installed in %s", pin.version, dest)
    return dest


def _unpack(archive: Path, dest: Path, cancel: Cancel | None) -> None:
    dest.mkdir()
    try:
        with tarfile.open(archive) as tar:
            count = size = 0
            for member in tar:
                if cancel is not None and cancel.cancelled:
                    raise Cancelled()
                count += 1
                size += max(member.size, 0)
                if count > _MAX_MEMBERS or size > _MAX_UNPACKED:
                    raise HelperError("the sign-in helper archive is far too large")
                # filter="data" refuses absolute paths, ``..``, escaping links and devices.
                tar.extract(member, dest, filter="data")
    except tarfile.TarError as exc:
        raise HelperError(f"the sign-in helper could not be unpacked ({exc})") from exc


# ---- run ----------------------------------------------------------------------------------
#: Set by a packaged Nadare (PyInstaller, the AppImage) for its own libraries; the window runs
#: on the desktop's (or its own download's) and must not load ours.
_BUNDLE_VARS = (
    "PYTHONPATH",
    "PYTHONHOME",
    "QT_PLUGIN_PATH",
    "QML2_IMPORT_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
    "GI_TYPELIB_PATH",
    "GTK_PATH",
    "GTK_EXE_PREFIX",
    "GTK_DATA_PREFIX",
    "GDK_PIXBUF_MODULE_FILE",
    "GSETTINGS_SCHEMA_DIR",
    "GIO_MODULE_DIR",
)
#: The answer is one short line; this much output without one means something is wrong.
_MAX_OUTPUT = 1024 * 1024
_MAX_LINE = 64 * 1024
#: How long the window gets to close itself after answering, before it is stopped.
_GRACE = 5.0


def _env() -> dict[str, str]:
    from . import process  # not at import time: process pulls in much of the core

    env = process.drop_secret_env(process.child_environ())
    if getattr(sys, "frozen", False):
        process.restore_host_env(env)
        for name in _BUNDLE_VARS:
            env.pop(name, None)
    if sandbox.in_flatpak():
        # Chromium's sandbox needs namespaces a Flatpak app cannot create; Flatpak's is the
        # sandbox here.
        env["QTWEBENGINE_DISABLE_SANDBOX"] = "1"
    from . import steamdeck  # not at import time: it reads the config module

    if steamdeck.in_game_mode(env):
        # Under gamescope the page drew blank with Chromium's GPU on (#2279).
        flags = env.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
        if "--disable-gpu" not in flags:
            flags.append("--disable-gpu")
        env["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(flags)
    return env


def run(
    cmd: list[str],
    url: str,
    state: str,
    *,
    cancel: Cancel | None = None,
    timeout: float = TIMEOUT,
) -> str:
    """Show the sign-in window and return the token. Raises :class:`HelperClosed` when the
    user closed it, :class:`HelperTimeout` when it took too long, :class:`HelperError` on any
    other failure, ``Cancelled`` on cancel."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,  # the web engine is chatty; nothing in it is ours
        env=_env(),
        start_new_session=True,  # the window and its web engine processes are one group
    )
    answered = False
    try:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write((json.dumps({"url": url, "state": state}) + "\n").encode())
            proc.stdin.close()
        except OSError as exc:  # BrokenPipe: it died before reading
            raise HelperError("the sign-in window did not start") from exc
        answer = _read_answer(proc, cancel, time.monotonic() + timeout)
        answered = True
    finally:
        _stop(proc, grace=_GRACE if answered else 0.0)
    if answer.get("ok") and isinstance(answer.get("token"), str) and answer["token"]:
        return answer["token"]
    reason = str(answer.get("reason", ""))
    if reason == "closed":
        raise HelperClosed("the sign-in window was closed")
    if reason == "timeout":
        raise HelperTimeout("the sign-in took too long")
    raise HelperError(f"the sign-in window failed ({reason or 'no reason given'})")


def _exited(proc: subprocess.Popen) -> bool:
    """Whether the window has exited, without reaping it (its group id stays ours to kill)."""
    try:
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _stop(proc: subprocess.Popen, *, grace: float) -> None:
    """Give the window ``grace`` seconds to close itself, then stop it and everything it
    started (the web engine runs in helper processes of its own)."""
    deadline = time.monotonic() + grace
    while not _exited(proc) and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for pipe in (proc.stdin, proc.stdout):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass
    proc.wait()


def _answer_in(line: bytes) -> dict | None:
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) and "ok" in value else None


def _read_answer(proc: subprocess.Popen, cancel: Cancel | None, deadline: float) -> dict:
    """The first line on the window's stdout that is an answer; other lines are skipped."""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    pending = b""
    total = 0
    while True:
        if cancel is not None and cancel.cancelled:
            raise Cancelled()
        left = deadline - time.monotonic()
        if left <= 0:
            raise HelperTimeout("the sign-in took too long")
        ready, _, _ = select.select([fd], [], [], min(left, 0.2))
        if not ready:
            continue
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            continue
        if not chunk:
            raise HelperError("the sign-in window stopped without an answer")
        total += len(chunk)
        pending += chunk
        *lines, pending = pending.split(b"\n")
        for line in lines:
            answer = _answer_in(line)
            if answer is not None:
                return answer
        if total > _MAX_OUTPUT or len(pending) > _MAX_LINE:
            raise HelperError("the sign-in window stopped without an answer")
