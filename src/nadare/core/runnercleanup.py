# SPDX-License-Identifier: GPL-3.0-or-later
"""Quietly retire earlier Nadare pins after a successful download (#2488)."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path

from . import paths, process, runners, steamglue, steamtools

log = logging.getLogger(__name__)


def _managed(path: Path) -> bool:
    manifest = path / runners.FILE_MANIFEST
    return (
        path.parent == paths.runners_dir()
        and not path.is_symlink()
        and not manifest.is_symlink()
        and manifest.is_file()
        and not runners.verify_runner(path)
    )


def _protected(path: Path) -> bool:
    target = path.resolve()
    if any(value in target.parts for value in ("compatibilitytools.d", "steamapps")):
        return True
    if any(p.resolve() == target for p in runners.steam_runners()):
        return True
    for relative in steamglue._ROOTS:
        root = Path.home() / relative
        if target.is_relative_to(root.resolve()):
            return True
        if not (root / "steamapps").is_dir():
            continue
        text = steamglue.compat_text(root)
        mapped = steamtools.mapped_tools(text) if text is not None else None
        if mapped is None or path.name in mapped:
            return True
    prefixes = (str(path) + os.sep, str(target) + os.sep)
    return any(
        arg.startswith(prefixes)
        for record in process.ProcessScanRound().records()
        for arg in record.argv
    )


def after_download(pin: Path, profiles: Callable[[], dict]) -> None:
    """Only the family just installed can lose a build. Recheck usage before each removal."""
    family = runners.runner_family(pin)
    if not family or runners.installed_pinned(family) != pin or not _managed(pin):
        return
    for old in runners.unused_old_runners(profiles()):
        if runners.runner_family(old) != family or runners.standing(old) != "older":
            continue
        if not _managed(old) or _protected(old):
            continue
        if runners.runner_usage(profiles()).get(str(old)) != []:
            continue
        if runners.remove(old):
            log.info("Removed %s, replaced by %s", old.name, pin.name)
