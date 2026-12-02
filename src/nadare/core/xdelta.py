# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Apply a publisher's xdelta3 patch to an archive Nadare kept (#2116).

Brown Dust 2 publishes one VCDIFF (RFC 3284) patch per version hop, made by stock
``xdelta3`` with LZMA secondary compression. Nadare does not bundle a decoder and does not
carry VCDIFF itself: when ``xdelta3`` is on the machine (on PATH, which inside the Flatpak is
``/app/bin``) it is used, and where it is not the caller falls back to the full download.

The tool runs with a list argv (never a shell), writes its result to a temporary path the
caller renames into place only after checking it, and is stopped when that file grows past
the size the caller allows or the player stops the operation.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from .events import Cancel, Cancelled
from .process import child_environ

__all__ = ["BINARY", "XdeltaError", "apply", "find", "limit_for"]

#: The decoder Nadare looks for; ``xdelta3`` is packaged for most distributions.
BINARY = "xdelta3"
#: How often the temporary file is measured while the decoder runs.
_POLL = 0.05
#: Most bytes one hop may write when the plan says nothing about the result's size.
MAX_OUTPUT_BYTES = 4 << 30
#: Seconds to wait for a killed decoder before giving up on reaping it.
_REAP = 10.0


class XdeltaError(RuntimeError):
    """The decoder is unusable, or the patch did not apply."""


def find(which: Callable[[str], str | None] = shutil.which) -> str | None:
    """The system ``xdelta3``, or ``None`` (the full download is then the only way)."""
    return which(BINARY)


def limit_for(size: int | None) -> int:
    """Most bytes one hop may write: twice the declared result's size, within the ceiling."""
    if not size or size <= 0:
        return MAX_OUTPUT_BYTES
    return min(MAX_OUTPUT_BYTES, max(size * 2, 64 << 20))


def apply(
    binary: str,
    base: Path,
    patch: Path,
    out: Path,
    *,
    limit: int,
    cancel: Cancel | None = None,
) -> None:
    """Apply ``patch`` to ``base``, writing the result to ``out``.

    ``out`` is written afresh (any old one is removed first), and removed again when the
    decoder fails, so the caller never renames a half-written archive into place.
    """
    if cancel is not None:
        cancel.raise_if_cancelled()
    try:
        out.unlink(missing_ok=True)
    except OSError as exc:
        raise XdeltaError(f"cannot clear {out.name}: {exc}") from exc
    argv = [binary, "-d", "-f", "-s", str(base), str(patch), str(out)]
    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(  # noqa: S603 - a list argv, never a shell
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                env=child_environ(),
                start_new_session=True,
            )
        except OSError as exc:
            raise XdeltaError(f"cannot run {BINARY}: {exc}") from exc
        try:
            code = _wait(process, out, limit, cancel)
        except BaseException:
            _stop(process)
            out.unlink(missing_ok=True)
            raise
        if not code and _written(out) > limit:
            out.unlink(missing_ok=True)
            raise XdeltaError(f"{patch.name}: the patch writes more than {limit} bytes")
        if code:
            detail = _last_line(errors)
            out.unlink(missing_ok=True)
            raise XdeltaError(
                f"{patch.name}: the patch did not apply"
                + (f" ({detail})" if detail else f" ({BINARY} exit {code})")
            )


def _wait(process: subprocess.Popen[bytes], out: Path, limit: int, cancel: Cancel | None) -> int:
    """Wait for the decoder, stopping it when it writes too much or the player cancels."""
    while True:
        code = process.poll()
        if code is not None:
            return code
        if cancel is not None and cancel.cancelled:
            _stop(process)
            raise Cancelled()
        if _written(out) > limit:
            _stop(process)
            raise XdeltaError(f"the patch writes more than {limit} bytes")
        time.sleep(_POLL)


def _written(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Kill the decoder and anything it started, so no writer outlives the operation."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        process.kill()
    try:
        process.wait(timeout=_REAP)
    except subprocess.TimeoutExpired:
        pass


def _last_line(errors: object) -> str:
    """The last line the decoder wrote, cut short: enough to name the problem, no dump."""
    try:
        errors.seek(0)  # type: ignore[attr-defined]
        text = errors.read()  # type: ignore[attr-defined]
    except (OSError, ValueError):
        return ""
    if not isinstance(text, bytes):
        return ""
    lines = [line.strip() for line in text.decode("utf-8", "replace").splitlines()]
    lines = [line for line in lines if line]
    return lines[-1][:120] if lines else ""
