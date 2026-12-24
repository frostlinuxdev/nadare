# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Check that the host's graphics driver has matching Flatpak extensions.

Inside Nadare's Flatpak, NVIDIA's userspace comes from Flathub extensions named
after the exact host driver version. On a rolling distro the driver updates
first; until the matching 64-bit extension is installed, games fail with no
explanation. Mesa comes with the runtime.

32-bit programs always run in Proton's WoW64 mode inside the Flatpak (#2400), so the 32-bit
extensions (``Compat.i386``, ``GL32.*``) are neither checked nor installed.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import paths, process, sandbox

log = logging.getLogger(__name__)

ROOT = Path("/")

_VERSION = re.compile(r"Kernel Module.*?(\d+\.\d+(?:\.\d+)?)")


def parse_nvidia_version(text: str) -> str | None:
    """Return the host NVIDIA driver version from ``/proc/driver/nvidia/version``."""
    match = _VERSION.search(text)
    return match.group(1) if match else None


def extension_name(version: str) -> str:
    """The Flathub extension suffix for an NVIDIA driver version."""
    return "nvidia-" + version.replace(".", "-")


@dataclass(frozen=True)
class GlCheck:
    ok: bool
    summary: str
    fix: str = ""
    #: Flathub refs Nadare can install for the user, in the order they are needed.
    refs: tuple[str, ...] = ()


def _cannot_tell() -> GlCheck:
    return GlCheck(
        True,
        "Could not read the host's graphics driver, so the Flatpak graphics packages "
        "were not checked.",
    )


def _graphics_result(summary: str, refs: tuple[str, ...]) -> GlCheck:
    fix = "flatpak install flathub " + " ".join(refs) if refs else ""
    return GlCheck(False, summary, fix, refs)


# Most Nadare users are not terminal people: say what to press, never a command.
_NVIDIA_FIX_WORDS = (
    " Press Install, or install the updates in your software center. If neither finds "
    "it yet, Flathub has not added this driver yet; it usually does soon."
)


def _nvidia_check(version: str, gl64: Path) -> GlCheck:
    name = extension_name(version)
    if (gl64 / name).is_dir():
        return GlCheck(True, f"NVIDIA {version}, graphics package present")
    # Most Nadare users are not terminal people: say what to press, never a command, and
    # never "use the AppImage" (not a fix). A brand-new driver only waits for Flathub, which
    # adds it soon; Flatpak's own update fetches it too.
    summary = (
        f"Your NVIDIA driver is {version}, but the Flatpak does not have its matching "
        "graphics package yet, so games will not start." + _NVIDIA_FIX_WORDS
    )
    return _graphics_result(summary, (f"org.freedesktop.Platform.GL.{name}",))


def check(root: Path) -> GlCheck:
    """Check the Flatpak's 64-bit graphics extension without ever raising."""
    gl64 = root / "usr" / "lib" / "x86_64-linux-gnu" / "GL"
    version_file = root / "proc" / "driver" / "nvidia" / "version"

    try:
        if not root.is_dir():
            return _cannot_tell()
        try:
            text = version_file.read_text()
        except FileNotFoundError:
            text = ""  # no NVIDIA driver: Mesa
        except OSError:
            return _cannot_tell()
    except OSError:
        return _cannot_tell()

    version = parse_nvidia_version(text)
    if version is None:
        return GlCheck(True, "Mesa")
    return _nvidia_check(version, gl64)


def _install_failure(stderr: str) -> str:
    """A failure message with flatpak's own last line, plus the new-driver fallback."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    detail = lines[-1] if lines else "no reason was given"
    return (
        f"The packages could not be installed: {detail}. If your driver is brand new, "
        "Flathub may not have added it yet; it usually does soon, so try again later or "
        "install the updates in your software center."
    )


def install_missing(
    refs: tuple[str, ...], *, run=subprocess.run, timeout: int = 1800
) -> tuple[bool, str]:
    """Install missing Flathub refs per user, through the host's Flatpak.

    Called from inside Nadare's Flatpak; ``flatpak-spawn --host`` runs the host
    command. A per-user install needs no password and is still found by a
    system-installed Nadare. Never raises: the caller shows the message.
    """
    if not refs:
        return True, ""

    env = process.child_environ()
    adds = [
        "flatpak-spawn",
        "--host",
        "flatpak",
        "remote-add",
        "--user",
        "--if-not-exists",
        "flathub",
        "https://dl.flathub.org/repo/flathub.flatpakrepo",
    ]
    installs = [
        "flatpak-spawn",
        "--host",
        "flatpak",
        "install",
        "--user",
        "-y",
        "--noninteractive",
        "flathub",
        *refs,
    ]
    try:
        added = run(
            adds, env=env, capture_output=True, text=True, errors="replace", timeout=timeout
        )
        if added.returncode != 0:
            return False, _install_failure(added.stderr)
        installed = run(
            installs, env=env, capture_output=True, text=True, errors="replace", timeout=timeout
        )
        if installed.returncode != 0:
            return False, _install_failure(installed.stderr)
    except subprocess.TimeoutExpired:
        return False, "Installing the packages took too long and was stopped."
    except FileNotFoundError:
        return False, "The host's flatpak command was not found, so nothing was installed."
    except OSError as exc:
        return False, f"The packages could not be installed: {exc}"
    return True, "Installed. Restart Nadare to use the new graphics packages."


def problem() -> GlCheck | None:
    """Return the graphics problem inside the Flatpak, otherwise None."""
    try:
        if not sandbox.in_flatpak():
            return None
        result = check(ROOT)
        return None if result.ok else result
    except Exception:  # noqa: BLE001 - a startup check must never break the app
        return None


def wow64_needed() -> bool:
    """Whether Proton should run 32-bit programs in its WoW64 mode: always inside the Flatpak.

    WoW64 needs neither the i386 Compat extension nor a GL32 driver, so the Flatpak never has to
    install them (#2400), and every user takes the same tested path. Never raises.
    """
    try:
        return bool(sandbox.in_flatpak())
    except Exception:  # noqa: BLE001 - a launch must never break on this check
        return False


def runner_supports_wow64(proton: Path | str) -> bool:
    """Whether the runner's ``proton`` script reads ``PROTON_USE_WOW64``.

    Every runner in the catalog does; an older one ignores the switch, and its 32-bit programs
    then need 32-bit libraries the Flatpak no longer has. An unreadable script counts as
    supported: no warning rather than a wrong one.
    """
    try:
        with open(proton, "rb") as fh:
            return b"PROTON_USE_WOW64" in fh.read(4 * 1024 * 1024)
    except OSError:
        return True


def apply_wow64(env: dict[str, str]) -> None:
    """Turn WoW64 on in ``env`` when :func:`wow64_needed`; a value the user set wins."""
    if wow64_needed():
        env.setdefault("PROTON_USE_WOW64", "1")


_PV_UNRUNTIME_WRAPPER = """#!/bin/sh
export PRESSURE_VESSEL_ARCHITECTURES=x86_64-linux-gnu
unset PRESSURE_VESSEL_PREFIX
if [ -z "$PRESSURE_VESSEL_RUNTIME_BASE" ] ||
   [ ! -x "$PRESSURE_VESSEL_RUNTIME_BASE/pressure-vessel/bin/pressure-vessel-unruntime" ]; then
    # steamrt4/run prepends --variable-dir=$here/var unless explicitly overridden.
    case "$PRESSURE_VESSEL_VARIABLE_DIR:$1" in
        :--variable-dir=/*/var)
            here=${1#--variable-dir=}
            here=${here%/var} ;;
        *) here="${UMU_FOLDERS_PATH:-${XDG_DATA_HOME:-$HOME/.local/share}}/umu/steamrt4" ;;
    esac
    export PRESSURE_VESSEL_RUNTIME_BASE="$here"
fi
exec "${PRESSURE_VESSEL_RUNTIME_BASE}/pressure-vessel/bin/pressure-vessel-unruntime" "$@"
"""


def apply_pressure_vessel_arch(env: dict[str, str]) -> None:
    """Keep pressure-vessel probes on x86_64 inside the Flatpak.

    ``steamrt4/run`` unconditionally exports ``PRESSURE_VESSEL_ARCHITECTURES`` with both x86
    architectures before execing
    ``${PRESSURE_VESSEL_PREFIX:-$here/pressure-vessel}/bin/pressure-vessel-unruntime``.
    The Flatpak allows 32-bit syscalls for WoW64 (#2486) but still ships only 64-bit
    libraries (#2290). To skip i386 probes, we point ``PRESSURE_VESSEL_PREFIX`` at
    a wrapper that sets ``PRESSURE_VESSEL_ARCHITECTURES=x86_64-linux-gnu`` right after
    ``steamrt4/run`` sets it. A user's own ``PRESSURE_VESSEL_PREFIX`` or
    ``PRESSURE_VESSEL_ARCHITECTURES`` wins.
    """
    if not wow64_needed():
        return
    if "PRESSURE_VESSEL_PREFIX" in env or "PRESSURE_VESSEL_ARCHITECTURES" in env:
        return
    prefix = paths.cache_dir() / "pv-x86_64"
    wrapper = prefix / "bin" / "pressure-vessel-unruntime"
    try:
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        existing = wrapper.read_bytes() if wrapper.is_file() else None
        if existing != _PV_UNRUNTIME_WRAPPER.encode("utf-8"):
            wrapper.write_text(_PV_UNRUNTIME_WRAPPER, encoding="utf-8")
        if not os.access(wrapper, os.X_OK):
            wrapper.chmod(0o755)
    except OSError as exc:
        log.debug("Could not write pressure-vessel wrapper %s: %s", wrapper, exc)
        return
    env["PRESSURE_VESSEL_PREFIX"] = str(prefix)


#: Wait (up to 30 s) until the old Nadare has let go of its single-instance socket, then start
#: the GUI: a start while the old one still runs would only hand over to it and exit.
_RESTART_SCRIPT = (
    'n=0; while [ -S "$1" ] && [ "$n" -lt 150 ]; do sleep 0.2; n=$((n+1)); done; exec nadare gui'
)


def restart_argv(socket: str) -> list[str]:
    """The command that starts a fresh Nadare once this one has quit.

    Flatpak mounts its graphics packages when an instance starts, so a child inside this
    sandbox would still miss the new ones. The portal (``flatpak-spawn`` without ``--host``)
    starts a new instance of the app instead; ``--latest-version`` picks up an app update too.
    """
    return [
        "flatpak-spawn",
        "--latest-version",
        "/bin/sh",
        "-c",
        _RESTART_SCRIPT,
        "nadare-restart",
        socket,
    ]


def can_restart() -> bool:
    """Whether :func:`restart_nadare` has the program it needs."""
    return shutil.which("flatpak-spawn") is not None


def restart_nadare(socket: str, *, popen=subprocess.Popen) -> bool:
    """Start the fresh Nadare in the background; the caller quits right after. Never raises."""
    try:
        popen(  # noqa: S603 - fixed argv built above
            restart_argv(socket),
            env=process.child_environ(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError):
        return False
    return True


def guard_launch(backend) -> None:
    """Refuse to start a game while the Flatpak lacks the driver's 64-bit graphics package.

    Without it the game fails or runs without the GPU, and nothing says why. 32-bit programs
    run in WoW64 mode (:func:`wow64_needed`), so no 32-bit package matters. A Steam game
    is started by the host's Steam (#1224), so the Flatpak's packages do not matter there.
    Never raises anything but the refusal: an unexpected error lets the launch go ahead.
    """
    from .backends import BackendError
    from .directkinds import NATIVE_KINDS

    try:
        kind = getattr(backend, "kind", "")
        if kind == "steam" or kind in NATIVE_KINDS:
            return
        found = problem()
    except Exception:  # noqa: BLE001 - the check must never be what breaks a launch
        return
    if found is None or found.ok:
        return
    raise BackendError(
        found.summary + " (The Install button is on the banner at the top of Nadare; "
        "restart Nadare after it finishes.)"
    )


__all__ = [
    "ROOT",
    "GlCheck",
    "apply_pressure_vessel_arch",
    "apply_wow64",
    "check",
    "extension_name",
    "guard_launch",
    "install_missing",
    "parse_nvidia_version",
    "problem",
    "restart_argv",
    "restart_nadare",
    "runner_supports_wow64",
    "wow64_needed",
]
