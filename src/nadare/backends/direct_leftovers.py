# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Leftover cleanup state of a direct install: retired names it still owes (#1797, #2267).

Split out of :mod:`nadare.backends.direct` to keep that module under its size cap.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable
from pathlib import Path

from ..core import atomicfile, directdl
from .winegame import atomic_write_json

log = logging.getLogger("nadare.backends.direct")


class LeftoverStateMixin:
    """The ``leftovers.json`` record beside a direct install's other state files."""

    def _leftover_state_path(self) -> Path:
        return self.install_dir() / directdl.STATE_DIR / "leftovers.json"

    def _read_leftover_state(self) -> list[str]:
        """Retired names this install still owes, or ``[]`` when absent, stale or unsafe."""
        try:
            directdl._check_work_dirs(self.install_dir())
            raw = atomicfile.read_regular_text(
                self._leftover_state_path(), max_bytes=64 * 1024, errors="replace"
            )
        except (OSError, directdl.DirectError):
            return []
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(payload, dict):
            return []
        version = payload.get("version")
        names = payload.get("names")
        valid = isinstance(version, str) and bool(version) and isinstance(names, list)
        if not valid or not all(isinstance(name, str) and name for name in names):
            return []
        record = self._read_version_file()
        installed = str(record.get("version") or "") if record else ""
        return names if version == installed else []

    def _write_leftover_state(self, version: str, names: Iterable[str]) -> None:
        directdl._check_work_dirs(self.install_dir())
        atomic_write_json(
            self._leftover_state_path(),
            {"version": str(version), "names": sorted(set(names))},
        )

    def _clear_leftover_state(self) -> None:
        try:
            directdl._check_work_dirs(self.install_dir())
            self._leftover_state_path().unlink(missing_ok=True)
        except (OSError, directdl.DirectError) as exc:
            log.debug("%s: could not remove leftover state: %s", self.display_name, exc)

    def _leftovers_on_disk(self, names: Iterable[str]) -> list[str]:
        """The names still present; a link counts (never followed), a real folder not (#1797)."""
        root = self.install_dir()
        found: list[str] = []
        for name in names:
            try:
                path = root / directdl.safe_relative_path(name)
            except directdl.DirectError:
                continue
            if os.path.lexists(path) and not (path.is_dir() and not path.is_symlink()):
                found.append(name)
        return found
