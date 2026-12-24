# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Profile-based configuration with atomic saves and safe migration.

A profile is a dict. Shared keys live at the top level; per-game keys live under
``profiles``. ``active_profile`` selects one. Unknown keys are preserved so a
newer Nadare can add fields without clobbering them.
"""

from __future__ import annotations

import copy
import fcntl
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import atomicfile, legacywine, paths
from .atomicfile import sync_folder as _sync_dir

log = logging.getLogger(__name__)

#: Longest accepted profile name; also keeps derived log/path names sane.
MAX_PROFILE_NAME = 64

#: Characters that can never appear in a profile name: POSIX and Windows path
#: separators. Everything else printable (including Unicode) is allowed.
_PROFILE_NAME_SEPARATORS = frozenset("/\\")


def valid_profile_name(name: Any) -> bool:
    """True when ``name`` is safe as a profile key and filesystem segment.

    Profile names are joined onto :func:`nadare.core.paths.profiles_dir` (and
    used in log filenames), so a hand-edited or imported config must not smuggle
    a traversal, an absolute path or a drive letter in. Unicode letters and
    punctuation are allowed so existing non-ASCII profile names stay usable;
    empty names, ``.``/``..``, path separators, control/format characters,
    absolute paths and drive letters are always rejected, with a length cap.
    """
    if not isinstance(name, str) or not name:
        return False
    if name != name.strip() or len(name) > MAX_PROFILE_NAME:
        return False
    if name in (".", "..") or _PROFILE_NAME_SEPARATORS.intersection(name):
        return False
    # A leading ``-`` would be parsed as an option (``nadare launch -p -demo``).
    if name.startswith("-"):
        return False
    if Path(name).is_absolute() or re.match(r"^[A-Za-z]:", name):
        return False
    # ``isprintable`` rejects control/format characters and line/paragraph
    # separators while allowing Unicode letters and punctuation.
    return name.isprintable()


def _sanitize_profile_name(name: str) -> str:
    """Best-effort safe key for a hand-edited/imported profile name.

    Path separators and non-printable characters become ``-``, a leading drive
    letter is stripped, surrounding whitespace is trimmed and the result is
    truncated to :data:`MAX_PROFILE_NAME`.  The output is always either a valid
    profile name or ``""`` (the caller then falls back to ``"profile"``), so a
    migrated key can never fail :func:`valid_profile_name`.
    """
    cleaned = "".join(
        "-" if (ch in _PROFILE_NAME_SEPARATORS or not ch.isprintable()) else ch
        for ch in name
    )
    cleaned = cleaned.strip()
    # ``C:evil`` survives the separator pass (``:`` is printable) but still
    # fails validation via the drive-letter rule.
    cleaned = re.sub(r"^[A-Za-z]:", "", cleaned).strip()
    if cleaned in (".", "..") or not cleaned:
        return ""
    cleaned = cleaned[:MAX_PROFILE_NAME].strip()
    if not valid_profile_name(cleaned):
        return ""
    return cleaned


def _unique_profile_key(base: str, taken: set[str]) -> str:
    """Return ``base`` or a ``base-<n>`` variant not already in ``taken``."""
    if base not in taken:
        return base
    index = 2
    while True:
        suffix = f"-{index}"
        candidate = f"{base[: MAX_PROFILE_NAME - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
        index += 1


#: Defaults applied to every profile that lacks the key.
PROFILE_DEFAULTS: dict[str, Any] = {
    "backend": "",  # registry key, e.g. "stove-czn"
    "title": "",
    "install_dir": "",
    "prefix": "",
    "runner": "",  # Proton/GE/DW runner path or tag
    "launch_mode": "",  # backend-specific hint
    "remember_me": False,  # CZN: persist the launcher refresh token in the keyring
    "custom_background": "",
    "favourite": False,
    "added_at": "",
    "last_played": "",
    "hold_override": "",  # the signed hold ids this profile accepted with "start anyway"
    "extra": {},
}

#: The config format this build reads and writes. A change that older code would misread bumps
#: it and adds a step to :data:`MIGRATIONS`.
SCHEMA = 1

#: ``MIGRATIONS[n]`` turns a raw schema-``n`` config into schema ``n + 1``, in place (#6).
MIGRATIONS: dict[int, Callable[[dict[str, Any]], None]] = {}

TOP_DEFAULTS: dict[str, Any] = {
    "schema": SCHEMA,
    "active_profile": "",
    "lock_to_single_instance": True,
    "check_updates": True,
    "check_notices": True,  # safety notices; independent of check_updates
    "check_holds": True,  # let the signed hold list stop a launch the maintainers marked dangerous
    "inhibit_sleep": True,  # keep the screen awake and prevent sleep while a game runs
    "notify_when_done": True,  # a desktop notice when an install, update or repair ends
    "keep_in_tray": False,  # closing the window hides Nadare in the tray (#2256)
    "tray_icon": "colour",  # tray icon: colour (default), light or dark (#2463)
    "sandbox_steam_runtime": False,  # Flatpak Sandbox: run Proton in the Steam Runtime (#2395)
    "steam_deck_mode": True,  # on a Steam Deck only: GE-Proton + native Wayland by default
    "dismissed_update": "",  # release version whose banner the user closed
    "dismissed_notices": [],  # ids of notices the user closed
    "sandbox_broad_seen": [],  # games told at start that their folder stops the Sandbox (#1299)
    "flatpak_reach_seen": [],  # games told at start the Flatpak cannot see their folder (#1299)
    "sidebar_hide_uninstalled": False,  # hide games known not to be installed in the sidebar
    "sidebar_names": False,  # the games' names beside their icons in the sidebar
    "language": None,  # no saved choice: follow the desktop locale
    "download_speed_limit": 0,  # global MB/s; zero is unlimited
    "telemetry": False,  # always false; kept explicit for the record
    "wine_binary_migrated": False,  # generic Wine profiles were offered their old plain Wine
    "own_games_retired": False,  # own-game profiles were dropped once (core/owngames.py)
}

#: Defaults that every reader takes with ``data.get(key, default)``. A save keeps them
#: absent when the file never had them (following the default is not a choice).
OPTIONAL_TOP_KEYS: frozenset[str] = frozenset(
    {"download_speed_limit", "check_holds", "inhibit_sleep", "steam_deck_mode", "keep_in_tray",
     "tray_icon", "sandbox_steam_runtime", "sidebar_names"}
)

#: The copy a save replaced, kept beside the config while it still listed games (#2015).
BACKUP_SUFFIX = ".bak"

#: Set once a config has run the generic-profile Wine migration.
LEGACY_WINE_FLAG = "wine_binary_migrated"


#: Every top-level setting Nadare itself reads or writes. Anything else in a config without a
#: ``profiles`` section may be lost data and is kept aside (#365); these never are (#622).
KNOWN_TOP_KEYS: frozenset[str] = frozenset(TOP_DEFAULTS) | {
    "profiles",
    "sgdb_api_key",
    "default_monitor",
    "gpu",  # chosen GPU key (PCI address|vendor:device); absent means Automatic (#1947)
    "max_concurrent_installs",
    "output_expanded",
    "page_notice_expanded",
    "unofficial_notice_ack",
    "install_id",  # local maker of new game folders
    "libraries",  # game library roots the user added (core/libraries.py)
    "interrupted_downloads",  # installs closing stopped, offered back once (gui window_state)
}


#: Profile keys that must be real booleans, even when hand-edited as strings.
_PROFILE_BOOLS = ("remember_me", "accept_account_notice", "secure_mode", "favourite")


def profile_value(profile: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """Read a profile key from the top level, else its ``extra`` mapping.

    Backends and Settings both use this, so a hand-edited ``extra`` value is read
    the same way everywhere.
    """
    value = profile.get(key)
    if value not in (None, ""):
        return value
    extra = profile.get("extra")
    if isinstance(extra, Mapping) and extra.get(key) not in (None, ""):
        return extra[key]
    return default


def as_bool(value: Any, default: bool | None = None) -> bool | None:
    """A real boolean, or a hand-edited string/integer that clearly means one.

    ``json`` keeps ``"false"`` a string, which is truthy; accepting the common
    spellings prevents a setting from silently flipping on.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return default


def bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    """The same finite-integer/default/clamp rule for settings editors and consumers."""
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        count = default
    return max(minimum, min(maximum, count))


def _coerce_bool(value: Any, default: bool) -> bool:
    """Turn a hand-edited boolean into a real ``bool`` (or keep the default)."""
    return bool(as_bool(value, default))


def _now_stamp() -> str:
    """The moment, as the ISO-8601 UTC string the profile stamps use."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _new_profile(values: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return a fresh profile dict, never sharing nested objects with the defaults."""
    profile = copy.deepcopy(PROFILE_DEFAULTS)
    if values:
        profile.update(copy.deepcopy(dict(values)))
    for key in _PROFILE_BOOLS:
        if key in profile:
            profile[key] = _coerce_bool(profile[key], False)
    return profile


class ConfigReadError(OSError):
    """The config file exists but cannot be read; it is left untouched."""


class ProfileRemovedElsewhere(Exception):
    """A settings edit named a game that another Nadare process removed meanwhile.

    The save is refused instead of bringing the game back (user sim r3b05 F1).
    """

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} was removed by another Nadare window or command")
        self.name = name


@dataclass(frozen=True)
class SettingsDraft:
    """Detached application settings and, optionally, one existing game profile."""

    settings: dict[str, Any]
    profile: dict[str, Any] | None


@dataclass
class Config:
    path: Path = field(default_factory=paths.config_file)
    data: dict[str, Any] = field(default_factory=dict)
    #: Serialises mutation + :meth:`save` so a worker thread cannot race the
    #: GUI thread's write (and ``json.dump`` never sees a dict change size).
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    #: One-line user-facing note from :meth:`load` (a quarantined config).
    notice: str | None = field(default=None, repr=False, compare=False)
    #: Profiles deleted in this process, so :meth:`save` does not resurrect
    #: them when merging with the on-disk file.
    _removed: set[str] = field(default_factory=set, repr=False, compare=False)
    #: Profiles as last loaded/saved; a profile still equal to it was not
    #: touched here, so the on-disk copy wins on save.
    _snapshot: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    #: The same for the top-level settings, so a save only overwrites the keys
    #: this process actually changed.
    _top_snapshot: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    #: Profiles as their ``location`` record was last built in this process; one still equal to
    #: it is not looked up on the disk again.
    _located: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    #: Unsafe profile keys renamed by :meth:`load`, so a save still finds the
    #: on-disk entry instead of dropping the migrated profile.
    _renames: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    #: Set only on the detached copy :meth:`edit_settings` saves: the one game that edit is
    #: about, which must still be on disk if it was there when this process loaded it.
    _edited_profile: str | None = field(default=None, repr=False, compare=False)
    #: This is the app's own config: its saves set the process-wide download speed limit
    #: (see :meth:`use_download_budget`). A copy made by :meth:`edit_settings` keeps it.
    _owns_budget: bool = field(default=False, repr=False, compare=False)

    # ---- lifecycle ---------------------------------------------------------
    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        p = Path(path) if path else paths.config_file()
        notice = None
        present = p.exists()
        text: str | None = None
        if present:
            # Open non-blocking and require a regular file first: reading a FIFO would wait
            # forever for a writer (the same rule libraries._read applies to its manifest).
            try:
                fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
            except FileNotFoundError:
                present = False  # removed between exists() and the open: missing (#1207 b055)
            except OSError as exc:
                raise ConfigReadError(f"cannot read {p}: {exc.strerror or exc}") from exc
            else:
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise ConfigReadError(f"cannot read {p}: not a regular file")
                finally:
                    os.close(fd)
        if present:
            try:
                text = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                text = None
            except FileNotFoundError:
                present = False  # removed between the check and the read: missing (#1207 b055)
            except OSError as exc:
                raise ConfigReadError(f"cannot read {p}: {exc.strerror or exc}") from exc
        if present:
            try:
                if text is None:
                    raise ValueError("config is not valid UTF-8")
                raw = json.loads(text)
                if not isinstance(raw, dict):
                    raise ValueError("config root is not an object")
            except Exception:
                backup = cls._quarantine(p)
                raw = {}
                notice = (
                    f"{p} was unreadable (not valid JSON); "
                    + (f"it was moved to {backup}" if backup else "it could not be backed up")
                    + " and a fresh config is in use"
                )
            else:
                if cls._bad_profiles(raw):
                    # Valid JSON, wrong shape: normalising would drop entries and
                    # the next save would overwrite them. Keep a copy first.
                    backup = cls._quarantine(p, keep=True)
                    saved = f"saved to {backup}" if backup else "could not be backed up"
                    notice = f"{p} has profile entries that are not objects and were reset; {saved}"
                elif cls._missing_profiles_section(raw):
                    # A typo such as ``"profile"`` would otherwise look like an
                    # empty library, and the next save would erase the file.
                    backup = cls._quarantine(p, keep=True)
                    saved = (
                        f"a copy was saved to {backup}"
                        if backup
                        else "a copy could not be backed up"
                    )
                    notice = f"{p} has no profiles section; {saved}"
        else:
            raw = {}
        before_migration = copy.deepcopy(raw)
        schema_note = cls._check_schema(p, raw)
        if schema_note:
            notice = f"{notice}\n\n{schema_note}" if notice else schema_note
        renames: dict[str, str] = {}
        cfg = cls(path=p, data=cls._normalise(raw, renames), notice=notice)
        cfg._renames = dict(renames)
        # What the file held, per (new) name, before this load changed anything: a migration's
        # own edits must count as local edits against it, or the first save would take the old
        # on-disk paths and selection back as someone else's newer change (#868).
        on_disk = copy.deepcopy(cfg.data["profiles"])
        raw_active = raw.get("active_profile") if isinstance(raw, dict) else None
        if renames:
            moved = cfg._migrate_profile_dirs(renames)
            if moved:
                detail = "; ".join(f"{old!r} to {new!r}" for old, new in moved)
                message = (
                    f"Nadare renamed the profile {detail} and moved its game folder to match, "
                    "so your game and settings are still there."
                )
                cfg.notice = f"{notice}\n\n{message}" if notice else message
        cfg._snapshot = on_disk if renames else copy.deepcopy(cfg.data["profiles"])
        cfg._top_snapshot = cfg._top_level()
        if present and not cfg.data.get(LEGACY_WINE_FLAG):
            # A generic wine profile that already has a prefix was running on plain Wine;
            # remember which one, so the new Proton default does not switch it underneath.
            cfg._migrate_legacy_wine()
            cfg.data[LEGACY_WINE_FLAG] = True
        if cls._migrated(before_migration):
            # Like a rename, a migration's edits are local changes against what the file holds,
            # or the next save would keep the old format on disk and migrate again every start.
            held = cls._normalise(before_migration)
            cfg._snapshot = held["profiles"]
            cfg._top_snapshot = {k: v for k, v in held.items() if k != "profiles"}
            # A profile the migration dropped is a local removal, not someone else's new entry:
            # the next save must not adopt it back from the file (#1207 b054).
            cfg._removed |= set(cfg._snapshot) - set(cfg.profiles)
        if renames and isinstance(raw_active, str) and raw_active in renames:
            cfg._top_snapshot["active_profile"] = raw_active
        cfg._sweep_stale_temps()
        return cfg

    def use_download_budget(self) -> None:
        """Make this the config that drives the process-wide download speed limit.

        The app calls it once on the config it runs with (CLI, GUI). Loading any other
        config (a key lookup, doctor, a migration) or a worker saving its own copy then
        leaves the running limit alone (#2322 architecture 9).
        """
        self._owns_budget = True
        self._apply_budget()

    def _apply_budget(self) -> None:
        from .transfer import limiter

        limiter.attach(self.path.with_name(self.path.name + ".download-budget"))
        limiter.set_limit(self.data.get("download_speed_limit", 0))

    def _migrate_profile_dirs(self, renames: dict[str, str]) -> list[tuple[str, str]]:
        """Move ``profiles/<old>`` to ``profiles/<new>`` for renamed keys.

        Only the default tree is moved, and only when the old one exists and the
        new one does not, so a user's explicit paths or an existing new tree are
        never overwritten. Returns the renames that actually moved a folder.
        """
        root = paths.profiles_dir()
        moved: list[tuple[str, str]] = []
        for old, new in renames.items():
            relative = Path(old)
            # An unsafe key can contain ``..`` or be absolute; never follow it
            # outside the profiles root while cleaning up its old default tree.
            if relative.is_absolute() or ".." in relative.parts:
                continue
            old_dir = root / relative
            new_dir = root / new
            if any(old_dir == root / other for other in self.profiles if other != new):
                # "Game/" names the same folder as the valid profile "Game": that folder is
                # Game's, never the renamed entry's (storage review round 2, B1).
                continue
            if not old_dir.is_dir() and new_dir.is_dir():
                # A previous run moved it but could not save the config (``nadare list``
                # for one does not): point the stored paths at the moved folder too.
                self._repoint_paths(self.profiles.get(new, {}), old_dir, new_dir)
                continue
            if not old_dir.is_dir() or new_dir.exists():
                continue
            try:
                new_dir.parent.mkdir(parents=True, exist_ok=True)
                old_dir.rename(new_dir)
            except OSError as exc:
                log.warning("could not move profile folder %s to %s: %s", old_dir, new_dir, exc)
                continue
            self._repoint_paths(self.profiles.get(new, {}), old_dir, new_dir)
            moved.append((old, new))
        return moved

    @staticmethod
    def _repoint_paths(value: Any, old_dir: Path, new_dir: Path) -> None:
        """Rewrite stored paths under ``old_dir`` to ``new_dir`` (the folder was just moved)."""
        # As in interrupted moves, carry install evidence but leave removal
        # exceptions behind. Import here because storage itself reads Config.
        from . import relocate

        relocate._repoint(value, old_dir, new_dir)

    @classmethod
    def _check_schema(cls, p: Path, raw: dict[str, Any]) -> str | None:
        """Bring ``raw`` to :data:`SCHEMA` in place; return a note for the user, if any.

        A missing or malformed number counts as the current format. A newer one (a newer Nadare
        wrote the file) is loaded as far as this build understands it, after keeping a copy; the
        marker on disk stays, because :meth:`save` only writes keys this process changed. An older
        one runs :data:`MIGRATIONS` in order; a failing step keeps a copy and loads what it can.
        """
        current = SCHEMA
        found = raw.get("schema")
        if isinstance(found, bool) or not isinstance(found, int) or found < 1:
            raw["schema"] = current
            return None
        if found > current:
            backup = cls._quarantine(p, keep=True)
            saved = f"a copy was saved to {backup}" if backup else "a copy could not be backed up"
            raw["schema"] = current
            return (
                f"{p} was written by a newer Nadare (config format {found}, this one reads "
                f"{current}); settings this version does not know may be ignored, and {saved}"
            )
        version = found
        while version < current:
            step = MIGRATIONS.get(version)
            # Each step runs on a copy and is kept only when it finishes: a step that fails
            # half way leaves the data as the last finished step left it, and the marker names
            # that format, so a later Nadare with a fixed step runs it again (#1476).
            candidate = copy.deepcopy(raw)
            try:
                if step is not None:
                    step(candidate)
            except Exception as exc:  # noqa: BLE001 - a bad step must not lose the library
                log.warning("config migration from format %s failed: %s", version, exc)
                backup = cls._quarantine(p, keep=True)
                saved = (
                    f"a copy was saved to {backup}" if backup else "a copy could not be backed up"
                )
                raw["schema"] = version
                return f"{p} could not be updated from config format {version}; {saved}"
            raw.clear()
            raw.update(candidate)
            version += 1
        raw["schema"] = current
        return None

    @staticmethod
    def _migrated(raw: dict[str, Any]) -> bool:
        """True when ``raw`` (as read) holds an older, valid config format."""
        found = raw.get("schema")
        return isinstance(found, int) and not isinstance(found, bool) and 1 <= found < SCHEMA

    @staticmethod
    def _bad_profiles(raw: dict[str, Any]) -> bool:
        """True when ``profiles`` (or an entry in it) has the wrong JSON type."""
        if "profiles" not in raw:
            return False
        profiles = raw["profiles"]
        if not isinstance(profiles, dict):
            return True
        return any(not isinstance(prof, dict) for prof in profiles.values())

    @staticmethod
    def _missing_profiles_section(raw: dict[str, Any]) -> bool:
        """True when an existing config looks like it lost its ``profiles`` key.

        Only a file that carries data beyond the known top-level settings is
        suspicious: an empty object or a fresh settings-only config is a
        legitimate starting point. A key whose value is a dict of dicts is the
        giveaway for a typo such as ``"profile"`` or ``"games"``.
        """
        if not raw or "profiles" in raw:
            return False
        for value in raw.values():
            if (
                isinstance(value, dict)
                and value
                and all(isinstance(item, dict) for item in value.values())
            ):
                return True
        return any(key not in KNOWN_TOP_KEYS for key in raw)

    def _keep_library_copy(self) -> Path | None:
        """Write this process's config, games included, to ``<config>.library-<stamp>``."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = self.path.with_name(f"{self.path.name}.library-{stamp}-{uuid.uuid4().hex[:8]}")
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True, default=str)
                fh.flush()
                os.fsync(fh.fileno())
            return target
        except (OSError, TypeError, ValueError):
            return None

    @staticmethod
    def _quarantine(p: Path, *, keep: bool = False) -> Path | None:
        """Move (or, with ``keep``, copy) a malformed config aside.

        Moving stops a later ``save()`` destroying the file; copying keeps a
        config that is still loadable in place.
        """
        # Quarantine the file itself, not a symlink that points at it: moving
        # only the link would leave the unreadable file where save() replaces it.
        p = Path(os.path.realpath(p))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        # A second-granularity stamp collides when two corrupt configs land in
        # the same second; a short uuid keeps every quarantine distinct.
        suffix = uuid.uuid4().hex[:8]
        try:
            target = p.with_name(f"{p.name}.corrupt-{stamp}-{suffix}")
            if keep:
                shutil.copy2(p, target)
            else:
                os.replace(p, target)
            return target
        except OSError:
            return None

    @staticmethod
    def _normalise(
        raw: dict[str, Any], renames: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Merge defaults, migrate unsafe keys and normalise older profile aliases.

        ``renames`` is filled with every unsafe-key migration so :meth:`load`
        can move the matching default data folder before the user sees it.
        """
        data = copy.deepcopy(TOP_DEFAULTS)  # list/dict defaults are per config (#1207 b052)
        data.update(raw)
        # A hand-edited ``"false"`` is a truthy string; coerce known booleans so
        # the setting means what the file says.
        for key, default in TOP_DEFAULTS.items():
            if isinstance(default, bool):
                data[key] = _coerce_bool(data.get(key, default), default)
        if not isinstance(data.get("dismissed_notices"), list):
            data["dismissed_notices"] = []  # a hand-edited scalar must not break notices
        profiles = data.get("profiles")
        if not isinstance(profiles, dict):
            profiles = {}
        # Keys that are already safe are reserved up front so a migrated name
        # can never collide with one of them.
        reserved = {str(name) for name in profiles if valid_profile_name(str(name))}
        norm: dict[str, dict[str, Any]] = {}
        taken: set[str] = set()
        if renames is None:
            renames = {}
        for name, prof in profiles.items():
            key = str(name)
            if valid_profile_name(key):
                final = key
            else:
                # Never silently drop a profile: migrate an unsafe key to a safe
                # one, preserving the entry's install_dir/prefix/runner. Only
                # creation (``add_profile``/the GUI) rejects outright.
                base = _sanitize_profile_name(key) or "profile"
                final = _unique_profile_key(base, taken | reserved)
                renames[key] = final
                log.warning("migrated unsafe profile name %r to %r", key, final)
            taken.add(final)
            merged = _new_profile(prof if isinstance(prof, dict) else None)
            Config._normalise_legacy_keys(merged)
            norm[final] = merged
        data["profiles"] = norm
        # Re-point the active profile through the rename map, so migrating the
        # active key does not silently select a different game.
        active = data.get("active_profile")
        if not isinstance(active, str):
            active = data["active_profile"] = ""
        if not isinstance(data.get("language"), (str, type(None))):
            data["language"] = TOP_DEFAULTS.get("language")
        if active in renames and renames[active] in norm:
            data["active_profile"] = renames[active]
        if data.get("active_profile") not in norm:
            data["active_profile"] = next(iter(norm), "")
        return data

    def _migrate_legacy_wine(self) -> None:
        """Write the old plain Wine into profiles that already had a Wine prefix.

        Only a one-time migration: a new generic game gets the Proton default.
        """
        found = legacywine.find_plain_wine()
        if found is None:
            return
        for profile in self.profiles.values():
            if profile.get("backend") != "wine":
                continue
            if str(profile_value(profile, "runner") or "").strip():
                continue
            if str(profile_value(profile, "proton_runner") or "").strip():
                continue
            if str(profile_value(profile, "wine_binary") or "").strip():
                continue
            raw_prefix = profile_value(profile, "prefix") or profile_value(
                profile, "wineprefix"
            )
            if not raw_prefix:
                continue
            try:
                prefix = Path(os.path.expanduser(str(raw_prefix)))
                if (prefix / "drive_c").is_dir():
                    profile["wine_binary"] = str(found)
            except (OSError, ValueError):
                continue

    @staticmethod
    def _normalise_legacy_keys(profile: dict[str, Any]) -> None:
        """Move old beta aliases onto the canonical keys, without losing values.

        When a canonical key is already set it wins; a conflicting old value is
        kept under ``extra["legacy"]`` so no hand-written data disappears.
        """
        extra = profile.get("extra")
        if not isinstance(extra, dict):
            extra = None
        for old, new in (("proton_runner", "runner"), ("wineprefix", "prefix")):
            legacy = profile.get(old)
            if legacy in (None, "") and extra is not None:
                legacy = extra.get(old)
            current = profile.get(new)
            if current in (None, "") and extra is not None:
                current = extra.get(new)
            if current in (None, "") and legacy not in (None, ""):
                profile[new] = legacy
                log.info("migrated old profile key %r to %r", old, new)
            elif legacy not in (None, "") and legacy != current:
                if extra is None:
                    extra = profile["extra"] = {}
                kept = extra.get("legacy")
                if not isinstance(kept, dict):
                    kept = extra["legacy"] = {}
                kept[old] = legacy
                log.info("kept old profile key %r under extra['legacy']", old)
            profile.pop(old, None)
            if extra is not None:
                extra.pop(old, None)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the config lock across a mutation followed by :meth:`save`.

        :meth:`BackendContext.set` runs on worker threads; taking this lock
        around the mutation and the write serialises it against a GUI-thread
        save and stops ``json.dump`` from iterating a dict that another thread
        is resizing.  The lock is re-entrant, so ``save()`` may be called from
        inside the block.
        """
        with self._lock:
            yield

    def profiles_copy(self) -> dict[str, dict[str, Any]]:
        """A deep copy of every profile, taken under the lock a worker's save holds.

        For readers off the live dict (cleanup threads, the GUI): an unlocked copy can meet
        a dict that a save is resizing (#2322 architecture 1).
        """
        with self.locked():
            return copy.deepcopy(self.profiles)

    def snapshot(self) -> Config:
        """A detached copy of the settings, taken under the lock a worker's save holds.

        For work on another thread that only reads them (#2322 architecture 1). Saving the
        copy merges with the file like any save, but never changes this object, and the
        copy never sets the process-wide download limit.
        """
        with self.locked():
            copied = Config(path=self.path, data=copy.deepcopy(self.data))
            # What this object last read or wrote. Without it every value would count as
            # changed here, and a save would undo what others saved since.
            copied._snapshot = copy.deepcopy(self._snapshot)
            copied._top_snapshot = copy.deepcopy(self._top_snapshot)
            copied._removed = self._removed.copy()
            copied._renames = dict(self._renames)
            return copied

    def _top_level(self) -> dict[str, Any]:
        return {k: copy.deepcopy(v) for k, v in self.data.items() if k != "profiles"}

    @contextmanager
    def edit_settings(self, name: str | None = None) -> Iterator[SettingsDraft]:
        """Edit app settings and one optional profile, committing on normal exit.

        The thread lock covers drafting, validation, persistence and publication.
        A detached Config reuses save's file lock, three-way merge and durable
        writer. Failed edits or writes leave all live dictionaries and merge
        snapshots untouched. Retained drafts cannot mutate the committed data.
        """
        with self.locked():  # the lock BackendContext.set takes
            profile = copy.deepcopy(self.profile(name)) if name is not None else None
            draft = SettingsDraft(self._top_level(), profile)
            yield draft
            if "profiles" in draft.settings:
                raise ValueError("edit_settings cannot replace profiles")
            for values, defaults in (
                (draft.settings, TOP_DEFAULTS),
                (draft.profile or {}, PROFILE_DEFAULTS),
            ):
                for key, value in values.items():
                    if not isinstance(key, str):
                        raise TypeError("settings keys must be strings")
                    if isinstance(defaults.get(key), bool) and not isinstance(value, bool):
                        raise TypeError(f"{key} must be a boolean")
            # Validate before invoking save or touching the filesystem.
            json.dumps((draft.settings, draft.profile), allow_nan=False)
            pending = copy.copy(self)
            pending.data = copy.deepcopy(draft.settings)
            pending.data["profiles"] = copy.deepcopy(self.profiles)
            if name is not None:
                pending.profiles[name] = copy.deepcopy(draft.profile)
            pending._snapshot = copy.deepcopy(self._snapshot)
            pending._top_snapshot = copy.deepcopy(self._top_snapshot)
            pending._removed = self._removed.copy()
            pending._edited_profile = name
            pending.save()
            self._publish_settings(self.data, pending.data)
            self._snapshot = pending._snapshot
            self._top_snapshot = pending._top_snapshot
            self._removed.clear()

    @staticmethod
    def _publish_settings(live: dict[str, Any], saved: dict[str, Any]) -> None:
        """Publish recursively in place so existing profile/extra holders stay live."""
        for key in list(live):
            if key not in saved:
                del live[key]
        for key, value in saved.items():
            if isinstance(live.get(key), dict) and isinstance(value, dict):
                Config._publish_settings(live[key], value)
            else:
                live[key] = copy.deepcopy(value)

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Cross-process lock around the read-merge-write in :meth:`save`."""
        # Key the lock on the file a symlinked name points at, the same file
        # save() replaces, so every name for one config shares one lock.
        real = Path(os.path.realpath(self.path))
        lock_path = real.with_name(real.name + ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as exc:
                # Some filesystems (and network home directories) do not
                # implement flock. The write itself is still atomic; only the
                # read-merge-write serialisation is lost, so carry on.
                if exc.errno not in atomicfile.FLOCK_UNSUPPORTED:
                    raise
                log.warning("file locking is unsupported on %s: %s", lock_path, exc)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def _sweep_temps(parent: Path) -> None:
        """Delete only Nadare's own ``.config-*.tmp`` save leftovers."""
        try:
            candidates = list(parent.glob(".config-*.tmp"))
        except OSError:
            return
        for tmp in candidates:
            try:
                if not tmp.is_symlink() and tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass

    def _sweep_stale_temps(self) -> None:
        """Sweep a killed save's temp while holding the same lock a save takes."""
        target = Path(os.path.realpath(self.path))
        if not target.parent.is_dir():
            return
        try:
            if next(target.parent.glob(".config-*.tmp"), None) is None:
                return
        except OSError:
            return
        try:
            with self._file_lock():
                self._sweep_temps(target.parent)
        except OSError:
            log.debug("could not sweep config temporary files in %s", target.parent)

    def save(self) -> Path:
        # Replace the file a symlink points at, not the link itself: a config
        # kept in a dotfiles repo must stay linked after a save.
        target = Path(os.path.realpath(self.path))
        with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            # A fresh config has no legacy profiles: mark the migration as done so it
            # never runs against games added later.
            self.data[LEGACY_WINE_FLAG] = True
            with self._file_lock():
                self._merge_disk_profiles()
                self._refresh_location_records()
                # The lock proves no other save is using an older temp: sweep a killed one.
                self._sweep_temps(target.parent)
                fd, tmp = tempfile.mkstemp(
                    dir=str(target.parent), prefix=".config-", suffix=".tmp"
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(self.data, f, indent=2, sort_keys=True)
                        f.write("\n")
                        f.flush()
                        os.fsync(f.fileno())
                    self._keep_previous(target)
                    os.replace(tmp, target)
                    _sync_dir(target.parent)
                    self._snapshot = copy.deepcopy(self.profiles)
                    self._top_snapshot = self._top_level()
                    self._removed.clear()
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
            if self._owns_budget:
                self._apply_budget()
            return self.path

    @staticmethod
    def _keep_previous(target: Path) -> None:
        """Copy the file a save is about to replace to ``config.json.bak`` (#2015).

        Only a copy that lists games is kept, so a library emptied by another writer never
        replaces the last good one. Never fails a save.
        """
        try:
            old = target.read_bytes()
            profiles = json.loads(old).get("profiles")
        except (OSError, ValueError, AttributeError):
            return
        if not isinstance(profiles, dict) or not profiles:
            return
        try:
            atomicfile.write(target.with_name(target.name + BACKUP_SUFFIX), old, mode=0o600)
        except OSError as exc:
            log.warning("could not keep a copy of %s: %s", target, exc)

    def _refresh_location_records(self) -> None:
        """Mirror each catalog game's legacy keys into its ``location`` record (#1372 2a).

        The legacy keys stay the truth for now; the record is rebuilt from them whenever the
        profile changed, and once after a start. A game that did not change is left alone: its
        drive may be asleep or gone, and looking there blocks the window. Never fails a save: a
        record that cannot be built stays as is.
        """
        from . import location

        for name, profile in self.profiles.items():
            if isinstance(profile, dict) and self._located.get(name) != profile:
                try:
                    location.refresh_record(profile, name)
                    # No record is right only for a game outside the catalog; else it failed.
                    if location.record_is_current(profile) or not location.catalog_kind(
                        profile.get("backend")
                    ):
                        self._located[name] = copy.deepcopy(profile)
                except Exception as exc:  # noqa: BLE001 - a record must never cost a save
                    log.warning("could not record where %s lives: %s", name, exc)

    def disk_profile_names(self) -> set[str] | None:
        """Profile names currently in the file, or ``None`` when it cannot be read.

        ``None`` (unreadable, missing, not JSON, no ``profiles`` object) must never
        be mistaken for "every profile was removed".
        """
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        profiles = raw.get("profiles")
        if not isinstance(profiles, dict):
            return None
        return {
            self._renames.get(str(name), str(name))
            for name, prof in profiles.items()
            if isinstance(prof, dict)
        }

    @staticmethod
    def _merge_profile(
        snapshot: dict[str, Any], local: dict[str, Any], disk: dict[str, Any]
    ) -> dict[str, Any]:
        """Three-way merge mappings: local edits win, untouched keys take disk.

        Nested mappings are merged by key too, so independent edits (such as
        separate ``extra_env`` variables) are retained. A key removed locally
        stays removed even if the other process changed it; a disk-only key is
        kept.
        """
        missing = object()

        def merge_mapping(
            base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any]
        ) -> dict[str, Any]:
            merged = dict(ours)
            for key in set(base) | set(ours) | set(theirs):
                base_value = base.get(key, missing)
                our_value = ours.get(key, missing)
                if (
                    isinstance(base_value, dict)
                    and isinstance(our_value, dict)
                    and isinstance(theirs.get(key), dict)
                ):
                    merged[key] = merge_mapping(base_value, our_value, theirs[key])
                    continue
                if base_value != our_value:
                    continue  # changed locally: keep the local value (or its absence)
                if key in theirs:
                    merged[key] = theirs[key]
                else:
                    merged.pop(key, None)
            return merged

        merged = merge_mapping(snapshot, local, disk)
        Config._normalise_legacy_keys(merged)
        return merged

    @staticmethod
    def _list_entry_key(key: str, item: Any) -> Any:
        """Identity of one entry for the top-level list merges.

        Libraries are the same root when their resolved paths match, even when
        one process stored a different spelling. Anything else (a damaged
        library entry, a notice id) is identified by its JSON value.
        """
        if key == "libraries" and isinstance(item, Mapping):
            raw = item.get("path")
            if isinstance(raw, str):
                return os.path.realpath(os.path.expanduser(raw))
        return json.dumps(item, sort_keys=True, default=str)

    @classmethod
    def _merge_list(
        cls, key: str, snapshot: list[Any], local: list[Any], disk: list[Any]
    ) -> list[Any]:
        """Three-way merge of an ordered list, first entry for an identity wins.

        The order is the snapshot, then local additions, then disk additions;
        removals on either side subtract from the shared base.
        """
        def index(items: list[Any]) -> tuple[dict[Any, Any], list[Any]]:
            values: dict[Any, Any] = {}
            order: list[Any] = []
            for item in items:
                ident = cls._list_entry_key(key, item)
                if ident not in values:
                    values[ident] = item
                    order.append(ident)
            return values, order

        base, base_order = index(snapshot)
        ours, our_order = index(local)
        theirs, their_order = index(disk)
        removed = (set(base) - set(ours)) | (set(base) - set(theirs))
        order = base_order + [i for i in our_order if i not in base]
        order += [i for i in their_order if i not in base and i not in ours]
        merged: list[Any] = []
        for ident in order:
            if ident in removed:
                continue
            if ident in ours:
                merged.append(ours[ident])
            elif ident in theirs:
                merged.append(theirs[ident])
            else:
                merged.append(base[ident])
        return merged

    def _merge_disk_lists(self, raw: dict[str, Any]) -> set[str]:
        """Merge list settings (libraries, notice ids) and return their keys.

        A wrong-shaped value keeps the old replace-on-save handling: only three
        real lists are merged.
        """
        merged_keys: set[str] = set()
        for key in ("libraries", "dismissed_notices"):
            present = key in self._top_snapshot or key in self.data or key in raw
            values = (
                self._top_snapshot.get(key, []),
                self.data.get(key, []),
                raw.get(key, []),
            )
            if not present or not all(isinstance(value, list) for value in values):
                continue
            self.data[key] = self._merge_list(key, *values)
            merged_keys.add(key)
        return merged_keys

    def _merge_disk_profiles(self) -> None:
        """Fold in what another process wrote since we loaded.

        Profiles only on disk are adopted unless this process removed them; a
        profile this process loaded from disk but the disk no longer has was
        removed elsewhere and is dropped, even if it changed here; for profiles
        on both sides, keys changed here win. Top-level
        settings this process did not change take the on-disk value. Called with
        the lock held, before writing.
        """
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError:
            return
        except ValueError:
            # Someone left text here that is not JSON (a hand edit cut short). The save that
            # follows replaces it, so keep a copy first, as load() does (final round).
            backup = self._quarantine(self.path, keep=True)
            log.warning("config on disk is not valid JSON; kept a copy at %s", backup)
            return
        if (
            not isinstance(raw, dict)
            or self._bad_profiles(raw)
            or self._missing_profiles_section(raw)
        ):
            # Valid JSON of the wrong shape would be overwritten by this save; keep a copy
            # first, exactly as load() already does.
            backup = self._quarantine(self.path, keep=True)
            log.warning("config on disk has the wrong shape; kept a copy at %s", backup)
            return
        disk = raw.get("profiles")
        if not isinstance(disk, dict):
            return
        # Follow the same unsafe-key renames this process applied on load, so
        # the old on-disk name is not mistaken for a profile we removed.
        disk_profiles: dict[str, dict[str, Any]] = {}
        for name, prof in disk.items():
            if not isinstance(prof, dict):
                continue
            final = self._renames.get(str(name), str(name))
            if valid_profile_name(final):
                # Read as load does: a hand-edited "false" must not come back truthy (#927).
                disk_profiles[final] = {
                    key: _coerce_bool(value, False) if key in _PROFILE_BOOLS else value
                    for key, value in prof.items()
                }
        disk = disk_profiles
        edited = self._edited_profile
        if edited is not None and edited in self._snapshot and edited not in disk:
            # Loaded from disk, gone from it now: another process removed this game. Its local
            # edit must not bring it back (r3b05 F1). Raised before anything is written.
            raise ProfileRemovedElsewhere(edited)
        if not disk and any(name in self._snapshot for name in self.profiles):
            # Every game this process loaded is gone on disk at once: more likely a writer
            # that started empty than a player removing them all. Removals still win below,
            # so keep this library beside the config first (audit 11-30 P09 F3).
            kept = self._keep_library_copy()
            log.warning("config on disk lists no games; kept this window's list at %s", kept)
        for name in list(self.profiles):
            # Loaded from disk and gone from it now: removed elsewhere, whatever this process
            # wrote into it since (play time, favourite, art, a recorded folder). Keeping a
            # locally changed one wrote the removed game back (C1, 2026-11-21).
            if name in self._snapshot and name not in disk:
                del self.profiles[name]
        for name, prof in disk.items():
            if not isinstance(prof, dict) or not valid_profile_name(name):
                continue
            if name in self._removed:
                continue
            if name not in self.profiles:
                # Only on disk: adopt it as before.
                merged = _new_profile(prof)
                Config._normalise_legacy_keys(merged)
                self.profiles[name] = merged
            elif name in self._snapshot:
                # Present here, in the last snapshot and on disk: merge per key.
                # Update in place: workers may hold a reference to this dict.
                local = self.profiles[name]
                merged = self._merge_profile(self._snapshot[name], local, prof)
                local.clear()
                local.update(merged)
            # A profile added locally but not saved yet keeps the local values.
        merged_lists = self._merge_disk_lists(raw)
        for key, value in raw.items():
            if key == "profiles" or key in merged_lists:
                continue
            if isinstance(TOP_DEFAULTS.get(key), bool):
                value = _coerce_bool(value, TOP_DEFAULTS[key])
            elif key == "dismissed_notices" and not isinstance(value, list):
                value = []
            if key not in self._top_snapshot:
                # A key this process had not seen when it loaded: another
                # process added it. Keep it unless we set our own value.
                self.data.setdefault(key, value)
            elif self.data.get(key) == self._top_snapshot[key]:
                self.data[key] = value
        # A key this process left untouched but the disk no longer has was
        # deleted elsewhere; do not write our old value back. A setting with a
        # default goes back to it (code reads ``data["language"]`` directly).
        # Optional speed/hold choices keep their absence; their readers supply defaults.
        for key in list(self.data):
            if key == "profiles" or key in raw:
                continue
            if key in self._top_snapshot and self.data[key] == self._top_snapshot[key]:
                if key in TOP_DEFAULTS and key not in OPTIONAL_TOP_KEYS:
                    self.data[key] = copy.deepcopy(TOP_DEFAULTS[key])
                else:
                    del self.data[key]
        active = self.data.get("active_profile")
        if not isinstance(active, str) or active not in self.profiles:
            self.data["active_profile"] = next(iter(self.profiles), "")

    # ---- profiles ----------------------------------------------------------
    @property
    def profiles(self) -> dict[str, dict[str, Any]]:
        return self.data["profiles"]

    @property
    def active(self) -> str:
        return self.data.get("active_profile", "")

    def profile(self, name: str | None = None) -> dict[str, Any]:
        key = name or self.active
        if key not in self.profiles:
            raise KeyError(f"no such profile: {key!r}")
        return self.profiles[key]

    def add_profile(self, name: str, **values: Any) -> dict[str, Any]:
        if not valid_profile_name(name):
            raise ValueError(f"invalid profile name: {name!r}")
        from . import libraries

        prof = _new_profile(values)
        libraries.reclaim_matching_trees(self, name, prof)
        if not prof.get("added_at"):
            prof["added_at"] = _now_stamp()
        self.profiles[name] = prof
        self._removed.discard(name)
        if not self.active:
            self.data["active_profile"] = name
        return prof

    def remove_profile(self, name: str) -> None:
        """Delete ``name`` and re-point ``active_profile`` if it pointed there."""
        self.profiles.pop(name, None)
        self._removed.add(name)
        if self.data.get("active_profile") == name:
            self.data["active_profile"] = next(iter(self.profiles), "")

    def set_active(self, name: str) -> None:
        if name not in self.profiles:
            raise KeyError(name)
        self.data["active_profile"] = name

    def mark_played(self, name: str) -> bool:
        """Stamp ``name`` as just played (the library's CONTINUE PLAYING order).

        Called when a launch really starts the game, not when the button is pressed, so a refused
        or failed launch does not push a game to the front. Returns False for an unknown profile.
        """
        prof = self.profiles.get(name)
        if prof is None:
            return False
        with self.locked():
            prof["last_played"] = _now_stamp()
        return True

    def set_favourite(self, name: str, favourite: bool) -> bool:
        """Pin or unpin ``name`` in the library's FAVOURITES strip."""
        prof = self.profiles.get(name)
        if prof is None:
            return False
        with self.locked():
            prof["favourite"] = bool(favourite)
        return True
