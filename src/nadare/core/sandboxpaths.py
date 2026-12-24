# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game Sandbox path tables (#1955).

A player who needs one mods folder on another disk used to have to turn the whole Sandbox off.
A game's profile may now list, by kind:

- ``sandbox_read_only``: host paths the game may read
- ``sandbox_bind``: host paths the game may read and write
- ``sandbox_symlinks``: links made inside the Sandbox, each ``{"link": ..., "target": ...}``
- ``sandbox_tmpfs``: extra empty private folders (in memory, gone when the game stops)

These are validated tables, not free-form bubblewrap arguments. Every entry is checked here; one
that fails is left out with its reason and the game still starts. Refused: a relative path, a
``..`` part, a missing path to bind, and anything that would give back what the Sandbox hides
(the filesystem root, the home folder or a folder holding it, a whole ``/mnt``, ``/media`` or
``/run/media``, the session folder with its bus, ``/proc``, ``/sys``, ``/dev``, Nadare's own
folders and the folders that hold keys). A folder inside ``/mnt`` is fine: that is the point.
A host path that is a link is resolved first and checked again where it leads.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import atomicfile, paths
from .config import profile_value
from .paths import inside as _inside

#: The profile key of each table, in the order its flags go on the command line: a private
#: folder first, so a bind or link can go inside it.
TABLES = (
    ("sandbox_tmpfs", "tmpfs"),
    ("sandbox_bind", "bind"),
    ("sandbox_read_only", "read_only"),
    ("sandbox_symlinks", "symlink"),
)

#: How each kind is named in a log line or the report.
LABELS = {
    "tmpfs": "private folder",
    "bind": "writable path",
    "read_only": "read-only path",
    "symlink": "link",
}

#: Drive folders the Sandbox hides whole (the same as ``gamesandbox._HIDDEN_MOUNTS``; a test
#: keeps the two equal). A folder inside one may be listed; the folder itself may not.
DRIVE_FOLDERS = ("/mnt", "/media", "/run/media")

#: The kernel's own trees: nothing in them is a game's to bind or hide.
SYSTEM_FOLDERS = ("/proc", "/sys", "/dev")

#: Folders of keys and sign-ins inside the home, refused even though the home's insides are not.
_KEY_FOLDERS = (".ssh", ".gnupg", ".pki", ".local/share/keyrings")


@dataclass(frozen=True)
class Entry:
    """One table entry as the profile gives it; ``problem`` is set when it could not be read."""

    kind: str
    path: str
    target: str = ""
    problem: str = ""


@dataclass(frozen=True)
class Checked:
    """An entry after its check: ``source`` is the host path to use (a link's target), ``place``
    where it appears inside the Sandbox, and ``reason`` why it may not be used (``""`` when it may).
    """

    entry: Entry
    source: Path | None
    reason: str
    place: Path | None = None

    @property
    def ok(self) -> bool:
        return not self.reason

    def describe(self) -> str:
        entry = self.entry
        what = f"{entry.path} -> {entry.target}" if entry.kind == "symlink" else entry.path
        return f"{LABELS.get(entry.kind, entry.kind)} {what}"


def read(profile: Mapping[str, object]) -> list[Entry]:
    """Every entry of the profile's tables (top level, else ``extra``), malformed ones flagged."""
    found: list[Entry] = []
    for key, kind in TABLES:
        value = profile_value(profile, key)
        if value is None:
            continue
        if not isinstance(value, list):
            found.append(Entry(kind, repr(value), problem=f"{key} must be a list"))
            continue
        for item in value:
            if kind == "symlink":
                if not isinstance(item, Mapping):
                    found.append(
                        Entry(
                            kind, repr(item), problem='a link must be {"link": ..., "target": ...}'
                        )
                    )
                    continue
                link, target = item.get("link"), item.get("target")
                if (
                    not isinstance(link, str)
                    or not isinstance(target, str)
                    or not link
                    or not target
                ):
                    found.append(
                        Entry(kind, repr(dict(item)), problem="a link needs both link and target")
                    )
                    continue
                found.append(Entry(kind, link, target))
            elif isinstance(item, str) and item:
                found.append(Entry(kind, item))
            else:
                found.append(Entry(kind, repr(item), problem="a path must be text"))
    return found


def _written(raw: str) -> tuple[Path | None, str]:
    """``raw`` as an absolute, normalised path, or why it cannot be one."""
    if "\x00" in raw:
        return None, "contains a NUL character"
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        return None, "is not an absolute path"
    if ".." in Path(expanded).parts:
        return None, "contains '..'"
    return Path(os.path.normpath(expanded)), ""


def _real(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.realpath(path))


def _same_link(path: Path, target: Path) -> bool:
    try:
        return os.path.islink(path) and Path(os.readlink(path)) == target
    except OSError:
        return False


def _links_record_path(home: Path, env: Mapping[str, str]) -> Path:
    return (
        _xdg(env, "XDG_STATE_HOME", home / ".local/state")
        / paths.app_name()
        / "sandbox-symlinks.json"
    )


def _read_made_links(home: Path, env: Mapping[str, str]) -> dict[str, str]:
    try:
        raw = _links_record_path(home, env).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _record_made_link(link: Path, target: Path, *, home: Path, env: Mapping[str, str]) -> None:
    if _read_made_links(home, env).get(str(link)) == str(target):
        return
    record = _links_record_path(home, env)
    with atomicfile.locked(record):
        made = _read_made_links(home, env)
        made[str(link)] = str(target)
        try:
            atomicfile.write(
                record,
                json.dumps(made, sort_keys=True).encode("utf-8"),
                mode=0o644,
                make_parent=True,
            )
        except OSError:
            pass


def _is_nadare_link(path: Path, *, home: Path, env: Mapping[str, str]) -> bool:
    """Whether ``path`` is a symlink whose target matches what Nadare last created there (#2269)."""
    recorded = _read_made_links(home, env).get(str(path))
    return bool(recorded) and _same_link(path, Path(recorded))


def prepare_link(
    link: Path,
    target: Path,
    *,
    home: str | os.PathLike[str],
    env: Mapping[str, str],
) -> str:
    """Replace an earlier Nadare-made symlink if its target changed, and record it (#2269)."""
    real_home = _real(home)
    if os.path.lexists(link) and not _same_link(link, target):
        if not _is_nadare_link(link, home=real_home, env=env):
            return "already exists on this computer"
        try:
            os.unlink(link)
        except OSError as exc:
            return f"could not replace previous link: {exc}"
    _record_made_link(link, target, home=real_home, env=env)
    return ""


def _xdg(env: Mapping[str, str], name: str, default: Path) -> Path:
    value = env.get(name, "")
    return Path(value) if os.path.isabs(value) else default


def protected_folders(home: Path, env: Mapping[str, str]) -> list[tuple[Path, str]]:
    """Nadare's own folders and the key folders, each with how a refusal names it.

    Both the game's environment and Nadare's own process are asked, since they can differ.
    """
    app = paths.app_name()
    own: list[Path] = []
    for name, sub in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_STATE_HOME", ".local/state"),
        ("XDG_CACHE_HOME", ".cache"),
    ):
        own.append(_xdg(env, name, home / sub) / app)
    # Nadare's own process: these already end in the app's name (#2260).
    own += [paths.config_dir(), paths.data_dir(), paths.state_dir(), paths.cache_dir()]
    found = [(_real(p), "Nadare's own settings, data or sign-ins") for p in own]
    found += [(_real(home / sub), "a folder that holds keys or sign-ins") for sub in _KEY_FOLDERS]
    return found


def _refused(
    path: Path, *, home: Path, runtime: Path | None, protected: list[tuple[Path, str]]
) -> str:
    """Why showing or covering ``path`` would undo what the Sandbox hides, or ``""``."""
    if path == Path("/"):
        return "the top of the filesystem"
    if path == home:
        return "your home folder"
    if path in home.parents:
        return "a folder that contains your home folder"
    for drive in DRIVE_FOLDERS:
        for hidden in (Path(drive), _real(drive)):
            if path == hidden or path in hidden.parents:  # /run holds /run/media (#2598)
                return f"all of {drive} (list a folder inside it)"
    for system in SYSTEM_FOLDERS:
        if _inside(path, Path(system)):
            return f"in {system}, which belongs to the system"
    if runtime is not None and (_inside(path, runtime) or path in runtime.parents):
        return f"the session folder {runtime} (session bus, keyring and agents)"
    for folder, what in protected:
        if _inside(path, folder) or path in folder.parents:
            return what
    return ""


def check(entry: Entry, *, home: str | os.PathLike[str], env: Mapping[str, str]) -> Checked:
    """Whether ``entry`` may go into the Sandbox, and the host path to use when it may."""
    if entry.problem:
        return Checked(entry, None, entry.problem)
    real_home = _real(home)
    runtime_raw = env.get("XDG_RUNTIME_DIR", "")
    runtime = _real(runtime_raw) if os.path.isabs(runtime_raw) else None
    rules = {
        "home": real_home,
        "runtime": runtime,
        "protected": protected_folders(real_home, env),
    }
    written, why = _written(entry.path)
    if written is None:
        return Checked(entry, None, why)
    # Normalize only the home link. The final link is the place to create, not its target.
    if entry.kind == "symlink" and written.is_relative_to(home):
        written = real_home / written.relative_to(home)
    why = _refused(written, **rules)
    if why:
        return Checked(entry, None, why)
    if entry.kind == "symlink":
        target, why = _written(entry.target)
        if target is None:
            return Checked(entry, None, f"its target {why}")
        if os.path.lexists(written) and not (
            _same_link(written, target) or _is_nadare_link(written, home=real_home, env=env)
        ):
            # bubblewrap cannot make a link where a file or folder already is. The same link,
            # or a link Nadare made on an earlier launch, it can keep or replace (#2260, #2269).
            return Checked(entry, None, "already exists on this computer")
        return Checked(entry, target, "", written)
    if entry.kind in ("bind", "read_only") and not written.exists():
        return Checked(entry, None, "does not exist")
    real = _real(written)
    if real != written:
        why = _refused(real, **rules)
        if why:
            return Checked(entry, None, f"leads to {real}, which is {why}")
    return Checked(entry, real, "", real)


#: Where a link may be made: bubblewrap makes it after every mount, and fails the whole launch
#: when the link's folder cannot be written there (``/opt``: Permission denied).
LINK_PLACES = (
    "your home folder, the game's prefix or game folder, a sandbox_tmpfs folder or a "
    "sandbox_bind folder"
)


def mounts_of(flags: list[str]) -> list[tuple[Path, str]]:
    """Each mount point in a bubblewrap command line with its kind: tmpfs, bind or read-only."""
    found: list[tuple[Path, str]] = []
    for i, flag in enumerate(flags):
        if flag in ("--bind", "--ro-bind", "--dev-bind") and i + 2 < len(flags):
            kind = "bind" if flag == "--bind" else "read-only"
            found.append((Path(flags[i + 2]), kind))
        elif flag == "--tmpfs" and i + 1 < len(flags):
            found.append((Path(flags[i + 1]), "tmpfs"))
    return found


def link_place_reason(link: Path, mounts: list[tuple[Path, str]], writable: list[Path]) -> str:
    """Why bubblewrap could not make ``link``, or ``""``.

    The mount that holds the link's folder is the deepest one, the later of two equal ones.
    It must be one of ``writable`` (the hidden home, the prefix, the game folder, the game's own
    tmpfs and bind entries), and not read-only.
    """
    folder = link.parent
    holder: tuple[Path, str] | None = None
    for point, kind in mounts:
        if _inside(folder, point) and (holder is None or len(point.parts) >= len(holder[0].parts)):
            holder = (point, kind)
    if holder is None or holder[1] == "read-only" or holder[0] not in writable:
        return (
            f"its folder {folder} cannot be written in the Sandbox (a link may go in {LINK_PLACES})"
        )
    return ""


def check_all(
    entries: list[Entry], *, home: str | os.PathLike[str], env: Mapping[str, str]
) -> list[Checked]:
    return [check(entry, home=home, env=env) for entry in entries]


__all__ = [
    "DRIVE_FOLDERS",
    "LABELS",
    "TABLES",
    "Checked",
    "Entry",
    "check",
    "check_all",
    "link_place_reason",
    "mounts_of",
    "prepare_link",
    "protected_folders",
    "read",
]
