# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The install marker and the recorded installed and published versions.

Split out of :mod:`nadare.backends.winegame`; the code is unchanged.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...core import (
    atomicfile,
    pairedstorage,
    paths,
    storage,
)
from ...core.backends import (
    UPDATE_CHECK_INTERVAL as UPDATE_CHECK_INTERVAL,
)
from ...core.backends import (
    BackendError,
)
from ...core.gameversion import (
    INCOMPLETE_MARKER,
    VERSION_FILE,
    read_version_record,
)
from .shared import (
    _atomic_write_json,
)

log = logging.getLogger("nadare.backends.winegame")

#: Present in ``install_dir`` while a direct sync runs and left behind when it is
#: interrupted. Status and verify treat it as "incomplete", so a cancelled or
#: failed install/update is not mistaken for a finished one just because the main
#: executable is already on disk. Installs from before this existed have no
#: marker and still count as installed.
INSTALL_MARKER = INCOMPLETE_MARKER

#: The marker's second line when the sync it guards updates a finished install (#831).
_UPDATE_LINE = re.compile(r"^update from (\S+) to (\S+)$")


def _marker_version(version: str) -> str:
    """A version as the marker can hold it: no whitespace, at most 64 characters."""
    return re.sub(r"\s", "_", str(version))[:64]


#: Written after a successful direct sync: the manifest version actually installed.
#: (``VERSION_FILE`` is owned by :mod:`nadare.core.gameversion`.)


class VersionsMixin:
    """Mixin for :class:`WineGameBackend`; see the module text."""

    def _install_marker_path(self) -> Path:
        return self.install_dir() / INSTALL_MARKER

    def _write_install_marker(self, update: tuple[str, str] | None = None) -> None:
        """Write the install-incomplete marker without following a link planted at its path.

        ``update`` (old, new version) records that the sync updates a finished install, so a
        restart after an interruption can say "update interrupted" instead of "not installed".

        The marker sits in a folder a game can write to. A plain ``write_text`` would truncate
        whatever a symlink there points at; a fresh sibling file moved over the name replaces the
        link itself (#964).
        """
        text = "sync in progress\n"
        if update is not None:
            old, new = (_marker_version(part) for part in update)
            text += f"update from {old} to {new}\n"
        atomicfile.write(self._install_marker_path(), text, mode=0o600, make_parent=True)

    def _install_incomplete(self) -> bool:
        # The game can write its folder: a link there is not Nadare's marker.
        marker = self._install_marker_path()
        return marker.is_file() and not marker.is_symlink()

    def _interrupted_update(self) -> tuple[str, str] | None:
        """``(old, new)`` when the incomplete sync was an update of a finished install (#831).

        The marker sits where the game can write, so a link there is not followed and only a
        little of the file is read.
        """
        try:
            text = atomicfile.read_regular_text(
                self._install_marker_path(), max_bytes=1024, errors="replace"
            )
        except OSError:
            return None
        for line in text.splitlines():
            match = _UPDATE_LINE.match(line.strip())
            if match:
                return _marker_version(match.group(1)), _marker_version(match.group(2))
        return None

    def _version_path(self) -> Path:
        return self.install_dir() / VERSION_FILE

    def _read_version_file(self) -> dict[str, Any] | None:
        """The version record from the last successful sync, or ``None``.

        Missing, unreadable or malformed files are treated as "not recorded"
        (installs from before this existed have no file).
        """
        payload = read_version_record(self.install_dir())
        version = payload.get("version") if payload is not None else None
        if not isinstance(version, str) or not version:
            return self._imported_version_record()
        return payload

    #: Reads the version a game keeps in its own files, for an install Nadare did not make
    #: (``install_dir -> str | None``); ``None`` for games without one.
    imported_version_reader = None

    def _imported_version_record(self) -> dict[str, Any] | None:
        """A read-only record from the game's own files when Nadare has none (#1975).

        Never for a Nadare install that stopped half way (its marker says so): that one
        must resume, not look finished.
        """
        reader = type(self).imported_version_reader
        if reader is None or self._install_incomplete():
            return None
        try:
            version = reader(self.install_dir())
        except Exception:  # noqa: BLE001 - a game's own file must never break status
            log.debug("%s: could not read the game's version", self.game_tag, exc_info=True)
            return None
        if not version:
            return None
        return {"version": version, "game_tag": str(self.game_tag), "imported": True}

    def _write_version_file(
        self, version: str, game_tag: str, extra: Mapping[str, Any] | None = None
    ) -> None:
        payload: dict[str, Any] = {
            "version": str(version),
            "game_tag": str(game_tag),
            "synced_at": datetime.now(UTC).isoformat(),
        }
        if extra:
            payload.update(extra)
        _atomic_write_json(self._version_path(), payload)

    def _latest_variant(self) -> str:
        """What besides the game decides the version published to this profile (default: nothing).

        A game whose download differs by an option (Wuthering Waves' resource quality) gives it
        here, so each variant caches its own latest version (#975)."""
        return ""

    def _latest_path(self) -> Path:
        variant = self._latest_variant()
        name = f"{self.game_tag}-{variant}" if variant else self.game_tag
        return paths.cache_dir() / "yostar-latest" / f"{name}.json"

    def _read_latest(self) -> dict[str, Any] | None:
        """The cached published version, or ``None`` when absent/corrupt."""
        try:
            payload = json.loads(self._latest_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        version = payload.get("version")
        if not isinstance(version, str) or not version:
            return None
        return payload

    def _write_latest(self, version: str, sizes: Mapping[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"version": str(version), "checked_at": int(time.time())}
        if sizes:
            payload.update({str(key): value for key, value in sizes.items()})
        _atomic_write_json(self._latest_path(), payload)

    def _published_sizes(self, manifest: Any) -> dict[str, Any]:
        """Numbers to cache beside the published version (a direct game: its plan's size)."""
        return {}

    def _version_record_extra(self, manifest: Any) -> dict[str, Any]:
        """Fields a game adds to the version record beside version and game tag."""
        return {}

    def _record_synced_version(self, manifest: Any) -> None:
        """Remember what a finished sync installed and publish it as latest."""
        try:
            self._write_version_file(
                manifest.version,
                manifest.game_tag,
                extra=self._version_record_extra(manifest),
            )
            self._write_latest(manifest.version, self._published_sizes(manifest))
        except OSError as exc:
            # A read-only install tree must not turn a finished update into a failure.
            log.debug("%s: could not record the synced version: %s", self.display_name, exc)
        # Kept in the profile, on the system disk: if this drive is gone later, the page says
        # so instead of "Not installed" (#2331). Only a finished sync gets here.
        # Only folders that exist now: a path never made is no proof of a drive.
        found = {
            key: str(folder)
            for key, folder in (("install_dir", self.install_dir()), ("prefix", self.prefix()))
            if folder.is_dir()
        }
        if not found:
            return
        try:
            # #2517 Stamp outside the config lock, then publish the proofs, installed
            # paths and retired Reinstall exceptions in one save, even after a crash.
            staged = dict(self.ctx.profile)
            layout_key = pairedstorage.LAYOUT_KEY
            staged[layout_key] = copy.deepcopy(staged.get(layout_key))
            stamped = pairedstorage.stamp_present_halves(staged)
            with self.ctx.config.locked():
                if stamped:
                    self.ctx.profile[layout_key] = staged[layout_key]
                raw_marks = self.ctx.profile.get(storage.REMOVED_HERE_KEY)
                if isinstance(raw_marks, list) and raw_marks:
                    present_norm = {str(storage._normalize(p)) for p in found.values()}
                    kept_marks = [
                        m
                        for m in raw_marks
                        if isinstance(m, str) and str(storage._normalize(m)) not in present_norm
                    ]
                    if kept_marks != raw_marks:
                        self.ctx.profile[storage.REMOVED_HERE_KEY] = kept_marks or None
                self.ctx.profile[storage.INSTALLED_PATHS_KEY] = found
                self.ctx.config.save()
        except OSError as exc:  # a read-only config must not fail a finished sync
            log.debug("%s: could not record the installed paths: %s", self.display_name, exc)

    def check_update(self) -> None:
        """Refresh the cached published version (direct mode only, offline-safe)."""
        if not self.direct_mode():
            return
        self._refresh_published_version()

    def refresh_published_version(self) -> None:
        """Refresh the cached published version when it is stale (direct mode; never raises)."""
        if self.direct_mode():
            self._refresh_published_version()

    def _indexed_version(self) -> str | None:
        """Use the published number for display only. Installs still verify the manifest."""
        from ...core import hosting, indexfetch, yostar

        if not self.ctx.game_page or not hosting.index_base():
            return None
        if (self.game_tag in yostar.GAME_TAGS
                and self.manifest_source() == hosting.yostar_index_url()):
            rel = "yostar/index.json"
        elif self.game_tag == "silverpalace" and (
            self.plan_kwargs()["manifest_index"] == hosting.silverpalace_index_url()
        ):
            rel = "silverpalace/index.json"
        else:
            return None
        key = yostar.index_key(self.game_tag)
        entry = indexfetch.version_document(rel, entry=key).get(key)
        if not isinstance(entry, dict):
            raise BackendError("No published version available.")
        version = entry.get("version")
        if isinstance(version, str) and version.strip():
            return version
        return None  # Older indexes name only the full manifest.

    def _refresh_published_version(self) -> None:
        """Refresh a stale cached version, swallowing manifest and cache errors."""
        try:
            if not self.ctx.config.data.get("check_updates", True):
                return
        except AttributeError:
            pass
        cached = self._read_latest()
        if cached is not None and self.ctx.published_version_fresh(cached.get("checked_at")):
            return
        try:
            version = self._indexed_version()
            if version:
                self._write_latest(version)
            else:
                manifest = self._load_manifest()
                self.ctx.cancel.raise_if_cancelled()
                self._write_latest(manifest.version, self._published_sizes(manifest))
            self.ctx.published_at = time.time()
        except (BackendError, RuntimeError, OSError) as exc:
            log.debug("%s: update check failed: %s", self.display_name, exc)
