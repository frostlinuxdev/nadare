# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Whether Nadare's Flatpak repository has another build than the one that runs.

A release can be out before its Flatpak is. The repository keeps the id of its newest build in
a small file, and Flatpak tells the app which build it is: while both are the same, there is
nothing to install yet.
"""

from __future__ import annotations

import configparser
import logging
import re
from collections.abc import Callable

from . import download, sandbox

log = logging.getLogger(__name__)

APP_ID = "io.github.frostlinuxdev.Nadare"
REPO = "https://flatpak.nadare.app/"
#: The branch of our own repository. A copy with another branch came from somewhere else.
BRANCH = "master"
COMMAND = f"flatpak update {APP_ID}"
_COMMIT = re.compile(r"[0-9a-f]{64}")
_ARCH = re.compile(r"[A-Za-z0-9_]+")


def _running() -> tuple[str, str] | None:
    """``(build id, arch)`` of this Flatpak, or ``None`` when it is not from our repository."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(sandbox.FLATPAK_INFO.read_text(encoding="utf-8"))
        instance = parser["Instance"]
    except (OSError, ValueError, KeyError, configparser.Error):
        return None
    commit, arch = instance.get("app-commit", ""), instance.get("arch", "")
    if instance.get("branch") != BRANCH:
        return None
    if not _COMMIT.fullmatch(commit) or not _ARCH.fullmatch(arch):
        return None
    return commit, arch


def _fetch(url: str) -> bytes:
    return download.http_get(url, timeout=10, max_bytes=1024)


def ready(fetch: Callable[[str], bytes] = _fetch) -> bool:
    """True when ``flatpak update`` has another build of Nadare to install."""
    running = _running()
    if running is None:
        return False
    commit, arch = running
    try:
        newest = fetch(f"{REPO}refs/heads/app/{APP_ID}/{arch}/{BRANCH}").decode("ascii").strip()
    except Exception:  # noqa: BLE001 - no answer means no sign, never a broken start
        log.debug("could not ask the Flatpak repository", exc_info=True)
        return False
    return _COMMIT.fullmatch(newest) is not None and newest != commit


__all__ = ["APP_ID", "COMMAND", "ready"]
