# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Refuse a umu runtime folder that something other than umu changed (#2094).

In the Sandbox the umu root is read-only, but each runtime folder (``steamrt4`` ...) stays
writable: pressure-vessel writes ``var`` and the platform folder. Its other top-level entries
are mounted read-only over it (#2012), yet a sandboxed game can still create names there or
replace the ``umu`` link, which umu runs instead of ``_v2-entry-point``, or add a newer
``*_platform_*`` folder, which umu would pick. The next launch of a game with the Sandbox off
would then run that outside it.

umu replaces a runtime folder whole when it installs or updates one, so a real folder holds
exactly the top-level names of its own ``mtree.txt.gz`` (read-only in the Sandbox) plus the
ones umu adds after unpacking. Every umu launch checks that first.
"""

from __future__ import annotations

import gzip
import os
import zlib
from collections.abc import Mapping
from pathlib import Path

from . import umu, umuplatform
from .backends import BackendError
from .events import Emitter, Event, emitter

ENTRY_POINT = "_v2-entry-point"
#: Names umu itself adds beside the unpacked archive (a failed marker rename leaves the
#: .tmp, #2142).
MARKERS = frozenset({".installed.ok", ".installed.ok.tmp"})  # umu's install marker (#2142)
UMU_ADDED = frozenset({"umu", ".installed.ok", ".installed.ok.tmp", "mtree.txt.gz"})
#: A runtime mtree is about 12 KB packed; anything far larger is not one.
_MTREE_LIMIT = 16 * 1024 * 1024


def listed_names(runtime: Path) -> frozenset[str] | None:
    """Top-level names in ``runtime``'s ``mtree.txt.gz``, or None when it cannot be read."""
    names: set[str] = set()
    try:
        with gzip.open(runtime / "mtree.txt.gz", "rt", encoding="utf-8", errors="replace") as fh:
            read = 0
            for line in fh:
                read += len(line)
                if read > _MTREE_LIMIT:
                    return None
                if not line.startswith("./"):
                    continue
                path = line[2:].split(" ", 1)[0].rstrip("\n")
                top = path.split("/", 1)[0]
                if top:
                    names.add(top)
    except (OSError, EOFError, zlib.error, UnicodeError):
        return None
    return frozenset(names) or None


def _link_problem(runtime: Path) -> str | None:
    link = runtime / "umu"
    if not os.path.lexists(link):
        return None
    try:
        if link.is_symlink() and os.readlink(link) == ENTRY_POINT:
            return None
    except OSError:
        pass
    return f"{runtime}: 'umu' is no longer the link umu made to {ENTRY_POINT}"


def problems(root: Path) -> list[str]:
    """One line per runtime folder under the umu ``root`` that umu did not leave as it is."""
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    found: list[str] = []
    for runtime in children:
        if runtime.name.startswith(".") or runtime.is_symlink() or not runtime.is_dir():
            continue  # umu's install scratch, its lock and its shim
        link = _link_problem(runtime)
        if link:
            found.append(link)
        listed = listed_names(runtime)
        if listed is None:
            continue  # older runtimes have no mtree: the link check above still holds
        try:
            present = {entry.name for entry in os.scandir(runtime)}
        except OSError:
            continue
        for name in sorted(MARKERS & present):  # writable in the Sandbox: plain files only
            entry = runtime / name
            if entry.is_symlink() or not entry.is_file():
                found.append(f"{runtime}: {name} is not a plain file")
        extra = sorted(present - listed - UMU_ADDED)
        if extra:
            found.append(f"{runtime}: unexpected {', '.join(extra)}")
    return found


def _runtimes(root: Path) -> list[Path]:
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    return [
        child
        for child in children
        if not child.name.startswith(".") and not child.is_symlink() and child.is_dir()
    ]


def refuse_if_changed(
    env: Mapping[str, str], *, sandboxed: bool = False, emit: Emitter | None = None
) -> None:
    """Raise :class:`BackendError` when the runtime folder this launch uses was changed.

    A launch outside the Sandbox also verifies the platform files when a sandboxed launch ran
    since the last check (#2099); a sandboxed one only marks them unchecked.
    """
    base = env.get("UMU_FOLDERS_PATH", "")
    roots = [Path(base) / "umu"] if os.path.isabs(base) else umu.shared_runtime_roots()
    found = [line for root in roots for line in problems(root)]
    if not found:
        for runtime in (rt for root in roots for rt in _runtimes(root)):
            if not sandboxed and umuplatform.needs_check(runtime):
                emitter(emit)(
                    Event(
                        "step",
                        "Checking the Steam Runtime files (a few seconds, only after a change)",
                    )
                )
            found.extend(umuplatform.problems(runtime, sandboxed=sandboxed))
    if found:
        raise BackendError(
            "The Steam Runtime folder was changed by something other than umu, so Nadare "
            "will not run it (" + "; ".join(found) + "). Remove it in Settings > Disk space "
            "(umu runtimes); Nadare downloads it again on the next Play."
        )


__all__ = ["ENTRY_POINT", "UMU_ADDED", "listed_names", "problems", "refuse_if_changed"]
