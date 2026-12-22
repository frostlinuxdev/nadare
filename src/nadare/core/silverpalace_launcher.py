# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace's publisher launcher, unpacked into the game's prefix (#1979).

The game only runs when its launcher starts it. Nadare downloads the installer the official
site's download link points to (pinned by the index), unpacks it with 7-Zip into
``C:\\Program Files\\SilverPalaceLauncherGlobal`` (the folder the installer itself uses) and
never runs the setup program. The launcher finds the game through its binding file in the
user's AppData: one JSON line naming the game folder and, on the next line, that line's
SHA-256 (a check, not a secret). Nadare writes it for the profile's game folder, so the
launcher shows Start Game for a Nadare install.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any

from . import atomicfile, installerpins, process, sevenzip
from . import download as _dl
from .events import Event
from .psoguard import wine_user_dir
from .sources import silverpalace

log = logging.getLogger(__name__)

#: The launcher's folder in the prefix, where the publisher's installer puts it.
LAUNCHER_DIR = Path("drive_c") / "Program Files" / "SilverPalaceLauncherGlobal"
#: The small program the shortcuts start; it runs the current versioned launcher.
LAUNCHER_EXE = "Launcher.exe"
#: The launcher itself, under its versioned folder; it patches the game while it runs.
LAUNCHER_APP = "SilverPalaceLauncherGlobal.exe"
#: The argument the publisher's desktop shortcut passes.
SHORTCUT_ARG = "--from-shortcut"
#: The launcher's settings folder under the Wine user's ``AppData/Roaming``.
APPDATA_DIR = "SilverPalaceLauncherGlobal"
BINDING_NAME = "game_install_binding.conf.dat"
#: Payload files a prefix Nadare manages has no use for.
_SKIPPED = frozenset({"Uninstaller.exe"})
#: The real binding is a few hundred bytes; anything this large is not it.
_BINDING_MAX = 64 * 1024


class SilverPalaceLauncherError(RuntimeError):
    """The launcher could not be prepared."""


def launcher_dir(prefix: Path) -> Path:
    return Path(prefix) / LAUNCHER_DIR


def launcher_path(prefix: Path) -> Path:
    return launcher_dir(prefix) / LAUNCHER_EXE


def binding_path(prefix: Path) -> Path:
    return wine_user_dir(Path(prefix)) / "AppData" / "Roaming" / APPDATA_DIR / BINDING_NAME


def game_folder_path(prefix: Path, game_dir: Path) -> str:
    """The game folder as the launcher must name it, with links resolved.

    The Sandbox shows the real folder at its own path (Flatpak shows only that one), so a
    path through a link (``~/Games`` -> another disk) could name nothing inside it (#1979).
    """
    return silverpalace.windows_path(Path(prefix).resolve(), Path(game_dir).resolve())


def bound_folder(prefix: Path) -> str | None:
    """The one game folder the binding names now, or ``None`` when it is not readable."""
    entries = _read_binding(binding_path(Path(prefix))) or []
    if len(entries) != 1 or not isinstance(entries[0], dict):
        return None
    folder = entries[0].get("SilverPalacerPath")
    return folder if isinstance(folder, str) else None


def same_folder(a: str, b: str) -> bool:
    return _same_folder(a, b)


def _launcher_complete(folder: Path) -> bool:
    """``Launcher.exe`` with at least one versioned program folder beside it."""
    return _plain_file(folder / LAUNCHER_EXE) and any(
        _plain_file(app) and not app.parent.is_symlink()
        for app in folder.glob(f"*/{LAUNCHER_APP}")
    )


def _refuse_links(path: Path, stop: Path) -> None:
    """Refuse when ``path`` or a folder between it and ``stop`` is a link (#2321)."""
    current = Path(path)
    stop = Path(stop)
    while True:
        if current.is_symlink():
            raise SilverPalaceLauncherError(f"refusing to write through the link {current}")
        if current == stop or current.parent == current:
            return
        current = current.parent


def _plain_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _same_folder(a: str, b: str) -> bool:
    return PureWindowsPath(a.replace("/", "\\")) == PureWindowsPath(b.replace("/", "\\"))


def _read_binding(path: Path) -> list[Any] | None:
    """The binding's entries, or ``None`` when it is absent, not a plain file or not intact."""
    try:
        text = atomicfile.read_regular_text(path, max_bytes=_BINDING_MAX)
        line, digest = text.split("\n")[:2]
        entries = json.loads(line)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    # A binding whose check line does not match is one the launcher would not trust.
    if hashlib.sha256(line.encode("utf-8")).hexdigest() != digest.strip().lower():
        return None
    return entries if isinstance(entries, list) else None


def write_binding(prefix: Path, game_dir: Path) -> bool:
    """Point the launcher at ``game_dir``; returns whether the file was written.

    The file keeps one entry, Nadare's game folder: another one would be a folder this
    prefix no longer plays from. A binding that already names the folder (the launcher writes
    it with forward slashes) is left as it is.
    """
    prefix = Path(prefix)
    path = binding_path(prefix)
    folder = game_folder_path(prefix, game_dir)
    current = _read_binding(path) or []
    if (
        len(current) == 1
        and isinstance(current[0], dict)
        and isinstance(current[0].get("SilverPalacerPath"), str)
        and _same_folder(current[0]["SilverPalacerPath"], folder)
    ):
        return False
    _refuse_links(path.parent, prefix / "drive_c")
    line = json.dumps(
        [{"SilverPalacerPath": folder, "version": 1}], separators=(",", ":"), ensure_ascii=False
    )
    text = line + "\n" + hashlib.sha256(line.encode("utf-8")).hexdigest()
    try:
        atomicfile.write(path, text, mode=0o644, make_parent=True)
    except OSError as exc:
        raise SilverPalaceLauncherError(f"cannot write the launcher's binding: {exc}") from exc
    return True


def _extract(sevenz: str, archive: Path, outdir: Path, run: Callable[..., Any]) -> None:
    try:
        result = run(
            [sevenz, "x", "-y", f"-o{outdir}", str(archive)],
            env=process.child_environ(),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SilverPalaceLauncherError(f"cannot unpack {archive.name}: {exc}") from exc
    if result.returncode != 0:
        raise SilverPalaceLauncherError(
            f"cannot unpack {archive.name}: {str(result.stderr or '').strip()}"
        )


def _copy_tree(src: Path, dest: Path) -> None:
    _refuse_links(dest, dest.parent)
    dest.mkdir(exist_ok=True)
    for child in sorted(src.iterdir(), key=lambda p: p.name):
        if child.is_symlink() or child.name in _SKIPPED:
            continue
        target = dest / child.name
        if child.is_dir():
            _copy_tree(child, target)
            continue
        if target.is_symlink():
            raise SilverPalaceLauncherError(f"refusing to write through the link {target}")
        shutil.copy2(child, target)


def _install(payload: Path, dest: Path, drive_c: Path) -> None:
    """Copy the unpacked launcher into ``dest``, its ``Launcher.exe`` last.

    An interrupted copy leaves no ``Launcher.exe``, so the next Play unpacks again instead
    of trusting a half-copied folder.
    """
    _refuse_links(dest, drive_c)
    staged = dest / (LAUNCHER_EXE + ".nadare-tmp")
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for child in sorted(payload.iterdir(), key=lambda p: p.name):
            if child.name == LAUNCHER_EXE or child.is_symlink() or child.name in _SKIPPED:
                continue
            target = dest / child.name
            if child.is_dir():
                _copy_tree(child, target)
            else:
                if target.is_symlink():
                    raise SilverPalaceLauncherError(f"refusing to write through the link {target}")
                shutil.copy2(child, target)
        if os.path.lexists(staged):
            staged.unlink()
        shutil.copy2(payload / LAUNCHER_EXE, staged)
        os.replace(staged, dest / LAUNCHER_EXE)
    except (OSError, shutil.Error) as exc:
        try:
            if os.path.lexists(staged):
                staged.unlink()
        except OSError:
            pass
        raise SilverPalaceLauncherError(f"cannot install the launcher: {exc}") from exc


def ensure_launcher(
    prefix: Path,
    *,
    data_dir: Path,
    download: Callable[[str, Path], Any] | None = None,
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., Any] | None = None,
    resolve_url: Callable[[], str] | None = None,
    pin_require: Callable[[str], Any] | None = None,
    pin_check: Callable[[Path], None] | None = None,
    emit: Callable[[Any], None] | None = None,
    cancel: Any = None,
) -> Path:
    """The launcher to start, unpacked from the pinned installer when it is missing.

    The prefix must exist. The installer is the one the site's download link points to now,
    and nothing is downloaded unless the index pins exactly that file. Once unpacked, the
    launcher updates itself; Nadare does not replace it.
    """
    prefix = Path(prefix)
    exe = launcher_path(prefix)
    drive_c = prefix / "drive_c"
    # A Launcher.exe whose program folder is gone cannot start the game: unpack again.
    if _launcher_complete(launcher_dir(prefix)):
        return exe
    if not drive_c.is_dir():
        raise SilverPalaceLauncherError("the Wine prefix is not ready; press Play again")
    sevenz = sevenzip.find(which=which or shutil.which)
    if not sevenz:
        raise SilverPalaceLauncherError(
            "7-Zip not found; install p7zip or 7zip so Nadare can unpack the publisher's "
            "launcher from its installer"
        )
    try:
        url = (resolve_url or silverpalace.resolve_installer_url)()
    except silverpalace.InstallerLinkError as exc:
        raise SilverPalaceLauncherError(f"cannot find the launcher installer: {exc}") from exc
    size: int | None = None
    if pin_require is None:
        pin = installerpins.require(silverpalace.INSTALLER_PIN_TAG, url, entry="Silver Palace")
        size = pin.parts[0].size
        if pin_check is None:

            def pin_check(path: Path) -> None:
                try:
                    installerpins.verify_file(path, pin)
                except installerpins.InstallerPinError as exc:
                    raise SilverPalaceLauncherError(
                        f"the launcher installer does not match Nadare's checksum list ({exc})"
                    ) from exc

    else:
        pin_require(url)  # before any file request
    if download is None:

        def download(u: str, dest: Path) -> Any:
            return _dl.download(
                u,
                dest,
                expected_size=size,
                emit=emit,
                cancel=cancel,
                redirect_allowed=silverpalace.installer_host_allowed,
            )

    cache = Path(data_dir)
    if emit is not None:
        emit(Event("step", "Downloading the Silver Palace launcher (one time)"))
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="sp-launcher-", dir=cache) as tmp:
            installer = Path(tmp) / "SilverPalace_setup.exe"
            try:
                download(url, installer)
            except (OSError, _dl.DownloadError) as exc:
                raise SilverPalaceLauncherError(
                    f"cannot download the launcher installer: {exc}"
                ) from exc
            if pin_check is not None:
                pin_check(installer)
            if emit is not None:
                emit(Event("step", "Installing the Silver Palace launcher"))
            payload = Path(tmp) / "payload"
            payload.mkdir()
            _extract(sevenz, installer, payload, run or subprocess.run)
            if not _launcher_complete(payload):
                raise SilverPalaceLauncherError(
                    f"the publisher's installer does not contain {LAUNCHER_EXE} and {LAUNCHER_APP}"
                )
            _install(payload, launcher_dir(prefix), drive_c)
    except OSError as exc:
        raise SilverPalaceLauncherError(f"cannot prepare the launcher: {exc}") from exc
    return exe
