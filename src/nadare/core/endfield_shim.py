# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Build and stage the Endfield launcher shim inside a Wine prefix.

Arknights: Endfield's launcher build expects to be started by the publisher's
launcher. Nadare therefore starts the game through a small Windows helper,
``suspend_start.exe --launcher <Games.exe> <game.exe>``, built from
``shim_src/suspend_start.c`` with mingw-w64. This module builds that
helper, obtains ``Games.exe`` (from a cached copy, the prefix, or the
publisher's launcher installer) and stages both inside the prefix so the game
can be launched with plain ``C:\\`` paths.
"""

from __future__ import annotations

import filecmp
import hashlib
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import download as _dl
from . import installerpins, process, sevenzip
from .events import Cancel, Cancelled, Emitter
from .shortcuts import command_hint

#: The pin document tag the index uses for this launcher installer.
INSTALLER_PIN_TAG = "endfield-installer"

#: Endpoint returning the current Gryphline launcher installer (``exe_url``).
LAUNCHER_API = (
    "https://launcher.gryphline.com/api/launcher/get_latest_launcher"
    "?appcode=CNKz1UJ80EQAzkPn&channel=6&sub_channel=6"
)

#: Hosts (and their subdomains) allowed to serve the launcher installer.
ALLOWED_INSTALLER_HOSTS = ("hg-cdn.com", "gryphline.com")

#: The helper also ships prebuilt (compiled from ``shim_src/suspend_start.c`` with mingw-w64), so
#: users without a compiler can still play. It is only used when it matches this digest, and
#: ``SHIM_PREBUILT_SOURCE_SHA256`` pins the source it was built from (a test keeps them in step).
SHIM_PREBUILT = Path(__file__).resolve().parents[1] / "assets" / "endfield_suspend_start.exe"
SHIM_PREBUILT_SHA256 = "a5e7e29c3996f80ce6f68a257ffb00651bd83672d8b946a1b896bd5c3a5b8fb2"
SHIM_PREBUILT_SOURCE_SHA256 = "f4283acd84c5820d3d83071b12775ed4d521b470cd908bbd2eb7d5b9ce923d5d"

#: Prefix-relative directory where the staged shim and launcher live.
_STAGE_PARTS = ("drive_c", "Games", ".nadare", "endfield-shim")


log = logging.getLogger(__name__)


class ShimError(RuntimeError):
    """The shim could not be built, or the launcher could not be obtained.

    ``step`` names what failed (``build``, ``fetch`` or ``extract``) and ``hint`` says what
    to do; both end up in the text the user sees.
    """

    def __init__(self, message: str, *, step: str = "", hint: str = "") -> None:
        text = f"{message} (step: {step})" if step else message
        if hint:
            text = f"{text}. {hint}"
        super().__init__(text)
        self.step = step
        self.hint = hint


def _report_hint() -> str:
    """What to tell the user when the publisher's launcher changes."""
    return (
        "The publisher may have changed its launcher; please report this "
        f"(Report a problem, or `{command_hint('report')}`)"
    )


_NETWORK_HINT = "Check your network connection and try again"


@dataclass(frozen=True)
class ShimFiles:
    """The staged ``suspend_start.exe`` and ``Games.exe`` inside the prefix."""

    shim: Path
    games: Path


def installer_host_allowed(url: str) -> bool:
    """True when ``url`` is https on a publisher host (or one of their subdomains)."""
    try:
        parsed = urllib.parse.urlparse(str(url))
        parsed.port  # noqa: B018 - raises for a port that is not a number
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_INSTALLER_HOSTS
    )


def win_path(prefix: Path, path: Path) -> str:
    """Return the Windows path Wine sees for ``path`` under ``prefix``."""
    drive_c = prefix / "drive_c"
    try:
        rest = path.relative_to(drive_c)
    except ValueError:
        parts = path.parts
        if path.is_absolute() and parts:
            parts = parts[1:]
        return "Z:\\" + "\\".join(parts)
    return "C:\\" + "\\".join(rest.parts)


def is_steam_build(install_dir: Path) -> bool:
    """True when ``install_dir`` looks like the Steam build of the game."""
    return (install_dir / "steam_api64.dll").is_file()


def launch_argv(shim_win: str, games_win: str, game_win: str, args: list[str]) -> list[str]:
    """The command line that starts the game through the shim."""
    return [shim_win, "--launcher", games_win, game_win, *args]


def _version_key(name: str) -> tuple[tuple[int, int], ...]:
    """Sort key for a version directory name; non-numeric parts sort lowest."""
    return tuple((1, int(part)) if part.isdigit() else (0, 0) for part in name.split("."))


def _plain_dirs(root: Path, parts: tuple[str, ...]) -> Path:
    """Walk and create ``root/parts...`` as real directories, refusing symlinks (#2320)."""
    here = Path(root)
    for part in parts:
        here = here / part
        if here.is_symlink():
            log.warning("endfield_shim: refusing symlinked folder %s", here)
            raise ShimError(f"Refusing to use symlinked folder {here} in the prefix", step="stage")
        try:
            here.mkdir(exist_ok=True)
        except FileExistsError:
            raise ShimError(f"{here} is not a folder", step="stage") from None
        except OSError as exc:
            raise ShimError(f"cannot create {here}: {exc}", step="stage") from exc
        if here.is_symlink() or not here.is_dir():
            log.warning("endfield_shim: refusing non-directory %s", here)
            raise ShimError(f"{here} is not a folder", step="stage")
    return here


def _existing_plain_dir(root: Path, parts: tuple[str, ...]) -> Path | None:
    """Return ``root/parts...`` only when every component is a real directory (#2320)."""
    here = Path(root)
    for part in parts:
        here = here / part
        if here.is_symlink():
            log.warning("endfield_shim: ignoring symlinked folder %s", here)
            return None
        if not here.is_dir():
            return None
    return here


def find_games_exe(prefix: Path) -> Path | None:
    """Return the newest ``Games.exe`` installed in the prefix, if any."""
    found: list[tuple[tuple[tuple[int, int], ...], Path]] = []
    for program_files in ("Program Files", "Program Files (x86)"):
        root = _existing_plain_dir(prefix, ("drive_c", program_files, "GRYPHLINK"))
        if root is None:
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not child.is_dir():
                if child.is_symlink():
                    log.warning("endfield_shim: ignoring symlinked version folder %s", child)
                continue
            exe = child / "Games.exe"
            try:
                info = exe.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                log.warning("endfield_shim: ignoring non-regular %s", exe)
                continue
            found.append((_version_key(child.name), exe))
    if not found:
        return None
    return max(found, key=lambda item: item[0])[1]


def _install_prebuilt(out: Path, prebuilt: Path, expected_sha256: str) -> bool:
    """Copy the shipped helper to ``out`` when it exists and matches ``expected_sha256``."""
    try:
        data = prebuilt.read_bytes()
    except OSError:
        return False
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        return False
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, out)
    except OSError:
        return False
    return True


def build_shim(
    out: Path,
    *,
    source: Path | None = None,
    cc: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    prebuilt: Path | None = None,
    prebuilt_sha256: str | None = None,
) -> Path:
    """Compile ``suspend_start.exe`` to ``out``, reusing a matching build.

    With no mingw-w64 compiler the shipped prebuilt helper is copied instead, when it still
    matches its pinned digest.
    """
    src = source if source is not None else Path(__file__).with_name("shim_src") / "suspend_start.c"
    stamp = out.with_name(out.name + ".src-sha256")
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    if out.is_file() and stamp.is_file():
        try:
            if stamp.read_text(encoding="ascii").strip() == digest:
                return out
        except OSError:
            pass

    compiler = cc or os.environ.get("CC") or "x86_64-w64-mingw32-gcc"
    resolved = which(compiler)
    if not resolved:
        if _install_prebuilt(
            out,
            prebuilt if prebuilt is not None else SHIM_PREBUILT,
            prebuilt_sha256 if prebuilt_sha256 is not None else SHIM_PREBUILT_SHA256,
        ):
            stamp.write_text(digest + "\n", encoding="ascii")
            return out
        raise ShimError(
            f"mingw-w64 compiler {compiler!r} not found",
            step="build",
            hint="Install mingw-w64 (mingw-w64-gcc on Arch, gcc-mingw-w64-x86-64 on "
            "Debian/Ubuntu) or set CC to a mingw-w64 gcc",
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    argv = [resolved, "-O2", "-s", "-municode", "-mwindows", "-o", str(tmp), str(src)]
    result = run(
        argv,
        env=process.child_environ(),
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise ShimError(
            f"cannot build {out.name} with {resolved}: {result.stderr.strip()}",
            step="build",
            hint=_report_hint(),
        )
    os.replace(tmp, out)
    stamp.write_text(digest + "\n", encoding="ascii")
    return out


def _atomic_copy(src: Path, dest: Path) -> None:
    """Copy a regular file ``src`` to ``dest`` without following symlinks on either side (#2320)."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    src_fd = os.open(src, flags)
    try:
        src_fh = os.fdopen(src_fd, "rb")
    except OSError:
        os.close(src_fd)
        raise
    with src_fh:
        if not stat.S_ISREG(os.fstat(src_fh.fileno()).st_mode):
            raise OSError(f"{src} is not a regular file")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dst_fd, temp_name = tempfile.mkstemp(
            dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp"
        )
        temporary = Path(temp_name)
        try:
            with os.fdopen(dst_fd, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            os.replace(temporary, dest)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def extract_games_exe(
    installer: Path,
    dest: Path,
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Path:
    """Extract ``Games.exe`` from a launcher installer and copy it to ``dest``."""
    sevenz = sevenzip.find(which=which)
    if not sevenz:
        raise ShimError(
            "7-Zip not found",
            step="extract",
            hint="Install p7zip or 7zip so Games.exe can be extracted from the launcher installer",
        )

    with tempfile.TemporaryDirectory(prefix="endfield-7z-") as tmpdir:
        result = run(
            [sevenz, "x", "-y", f"-o{tmpdir}", str(installer), "-r", "Games.exe"],
            env=process.child_environ(),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        if result.returncode != 0:
            raise ShimError(
                f"cannot extract Games.exe with {sevenz}: {result.stderr.strip()}",
                step="extract",
                hint=_report_hint(),
            )
        candidates = [path for path in Path(tmpdir).rglob("Games.exe") if path.is_file()]
        if not candidates:
            raise ShimError(
                "the launcher installer does not contain Games.exe",
                step="extract",
                hint=_report_hint(),
            )
        extracted = candidates[0]
        with open(extracted, "rb") as fh:
            if fh.read(2) != b"MZ":
                raise ShimError(
                    f"{extracted.name} is not a Windows executable",
                    step="extract",
                    hint=_report_hint(),
                )
        _atomic_copy(extracted, dest)
    return dest


def _obtain_games(
    prefix: Path,
    cache: Path,
    *,
    fetch_json: Callable[[str], Any],
    download: Callable[[str, Path], Any],
    which: Callable[[str], str | None],
    extract_run: Callable[..., subprocess.CompletedProcess[str]],
    pin_check: Callable[[str, Path], None] | None = None,
) -> Path:
    """Return a local ``Games.exe``: the cache, the prefix, or a fresh download."""
    if cache.is_file():
        return cache

    installed = find_games_exe(prefix)
    if installed is not None:
        try:
            _atomic_copy(installed, cache)
        except OSError as exc:
            log.warning("endfield_shim: refusing to cache %s: %s", installed, exc)
            raise ShimError(
                f"cannot copy Games.exe from the prefix: {exc}", step="stage"
            ) from exc
        return cache

    try:
        data = fetch_json(LAUNCHER_API)
    except Cancelled:
        raise  # Stop, not a network problem
    except Exception as exc:  # noqa: BLE001 - network, TLS, HTTP and JSON errors all land here
        raise ShimError(
            f"cannot ask the launcher API for the installer: {exc}",
            step="fetch",
            hint=_NETWORK_HINT,
        ) from exc
    url = data.get("exe_url") if isinstance(data, dict) else None
    if not isinstance(url, str) or not installer_host_allowed(url):
        raise ShimError(
            "the launcher API did not return an exe_url on an allowed host",
            step="fetch",
            hint=_report_hint(),
        )
    if pin_check is None:
        pin = installerpins.require(INSTALLER_PIN_TAG, url, entry="Endfield")

        def pin_check(url: str, path: Path) -> None:
            installerpins.verify_file(path, pin)

    cache.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="launcher-", suffix=".exe", dir=cache.parent)
    os.close(fd)
    installer = Path(name)
    try:
        try:
            download(url, installer)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ShimError(
                f"cannot download the launcher installer: {exc}",
                step="fetch",
                hint=_NETWORK_HINT,
            ) from exc
        try:
            pin_check(url, installer)
        except installerpins.InstallerPinError as exc:
            raise ShimError(
                f"the launcher installer does not match Nadare's published checksum list ({exc})",
                step="fetch",
                hint=_report_hint(),
            ) from exc
        extract_games_exe(installer, cache, which=which, run=extract_run)
    finally:
        installer.unlink(missing_ok=True)
        # Its name is new each time, so no later download could resume it.
        installer.with_name(installer.name + ".part").unlink(missing_ok=True)
    return cache


def ensure_files(
    prefix: Path,
    *,
    data_dir: Path,
    fetch_json: Callable[[str], Any] | None = None,
    download: Callable[[str, Path], Any] | None = None,
    extract_run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    source: Path | None = None,
    cc: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
) -> ShimFiles:
    """Build, obtain and stage the shim and ``Games.exe`` for ``prefix``.

    ``emit`` and ``cancel`` reach the one-time download of the publisher's launcher.
    """
    if fetch_json is None:

        def _fetch_json(url: str) -> Any:
            return _dl.fetch_json(url, cancel=cancel)

        fetch_json = _fetch_json
    if download is None:

        def _download(url: str, dest: Path) -> Any:
            return _dl.download(
                url, dest, emit=emit, cancel=cancel, redirect_allowed=installer_host_allowed
            )

        download = _download

    shim_cache = data_dir / "shim" / "suspend_start.exe"
    build_shim(shim_cache, source=source, cc=cc, which=which, run=run)

    games_cache = data_dir / "shim" / "Games.exe"
    games = _obtain_games(
        prefix,
        games_cache,
        fetch_json=fetch_json,
        download=download,
        which=which,
        extract_run=extract_run,
    )

    stage = _plain_dirs(prefix, _STAGE_PARTS)
    staged_shim = stage / "suspend_start.exe"
    staged_games = stage / "Games.exe"
    for src, dest in ((shim_cache, staged_shim), (games, staged_games)):
        try:
            dest_info = dest.lstat()
        except OSError:
            dest_info = None
        same = (
            dest_info is not None
            and stat.S_ISREG(dest_info.st_mode)
            and filecmp.cmp(src, dest, shallow=False)
        )
        if not same:
            try:
                _atomic_copy(src, dest)
            except OSError as exc:
                log.warning("endfield_shim: cannot stage %s: %s", dest, exc)
                raise ShimError(f"cannot stage {dest.name}: {exc}", step="stage") from exc

    return ShimFiles(shim=staged_shim, games=staged_games)
