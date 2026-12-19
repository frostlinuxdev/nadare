# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Steam Runtime's own system report, saved for ``nadare doctor`` (#1944).

``steam-runtime-system-info --verbose`` describes the container a Proton game really
runs in. Nadare locates the runtime the same way the Sandbox does (the ``srt-bwrap``
copies umu downloaded), runs the copy that sits beside it, and writes the output to
the log directory so a support report can carry it.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import atomicfile, paths, process, runlog

#: The file the output goes to, directly in :func:`nadare.core.paths.logs_dir` so the
#: support report can find it by name.
LOG_NAME = "steam-runtime-system-info.log"

#: The tool describes the host; thirty seconds is plenty and doctor must not hang.
TIMEOUT_SECONDS = 30.0

#: Where a runtime keeps the tool, relative to the build folder. pressure-vessel's
#: own copy is written to run on the host; the container's copies come after it.
_TOOL_PATHS = (
    "pressure-vessel/bin/steam-runtime-system-info",
    "pressure-vessel/libexec/steam-runtime-tools-0/steam-runtime-system-info",
    "files/usr/bin/steam-runtime-system-info",
    "files/bin/steam-runtime-system-info",
    "bin/steam-runtime-system-info",
    "steam-runtime-system-info",
)


class Skipped(Exception):
    """The report was not made; the message is the plain reason for the doctor line."""


def _builds() -> list[Path]:
    """The Steam Runtime build folders already on disk, newest first."""
    from . import userns

    builds: list[Path] = []
    for raw in userns.srt_bwrap_paths():
        # <build>/pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap
        path = Path(raw)
        if len(path.parents) > 3:
            builds.append(path.parents[3])
    return list(dict.fromkeys(builds))


def find_tool() -> Path | None:
    """The runtime's ``steam-runtime-system-info``, or ``None`` when it has none."""
    for build in _builds():
        for relative in _TOOL_PATHS:
            candidate = build / relative
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
    return None


def save_report(
    logs: Path | None = None,
    *,
    run=subprocess.run,
    timeout: float = TIMEOUT_SECONDS,
) -> Path:
    """Run the runtime's report and write it to ``logs``; raise :class:`Skipped` otherwise.

    ``run`` is injectable so tests never start the tool.
    """
    tool = find_tool()
    if tool is None:
        if _builds():
            raise Skipped("the Steam Runtime has no steam-runtime-system-info")
        raise Skipped("no Steam Runtime found")
    try:
        result = run(
            [str(tool), "--verbose"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=process.child_environ(),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise Skipped(f"steam-runtime-system-info timed out after {timeout:g} s") from None
    except OSError as exc:
        raise Skipped(
            f"could not start steam-runtime-system-info ({exc.strerror or exc})"
        ) from None
    folder = Path(logs) if logs is not None else paths.logs_dir()
    target = folder / LOG_NAME
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        output = result.stdout if isinstance(result.stdout, str) else ""
        # Mask lines and write mode 0600 atomically, matching run logs (#2502).
        masked_parts: list[str] = []
        for part in output.splitlines(keepends=True):
            if part.endswith("\r\n"):
                ending, body = "\r\n", part[:-2]
            elif part.endswith("\n"):
                ending, body = "\n", part[:-1]
            else:
                ending, body = "", part
            masked_parts.append(runlog.mask_log_line(body) + ending)
        payload = "".join(masked_parts).encode("utf-8", errors="replace")
        atomicfile.write(target, payload, mode=0o600)
    except OSError as exc:
        raise Skipped(f"could not write the log ({exc.strerror or exc})") from None
    return target


__all__ = ["LOG_NAME", "Skipped", "TIMEOUT_SECONDS", "find_tool", "save_report"]
