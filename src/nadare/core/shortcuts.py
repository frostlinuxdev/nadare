# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-profile launcher shortcuts: desktop entries and Steam non-Steam games.

Every generated shortcut starts Nadare (``nadare launch -p <profile>``) rather
than the game executable, so a game update, a moved install directory or a
renamed binary cannot break it. The module is pure Python: no Qt, no network.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import artwork, atomicfile, gameicons, process, sandbox, steamgrid, steamtools
from .logging import get_logger
from .profilenames import profile_display, short_name
from .steamtools import config_lock

log = get_logger("shortcuts")

#: Application id under which the Flatpak build is published.
FLATPAK_ID = "io.github.frostlinuxdev.Nadare"

#: Characters that force a Desktop Entry ``Exec`` argument to be quoted. The
#: spec reserves these; quoting them is always safe.
_EXEC_RESERVED = set(' \t\n"\'\\><~|&;$*?#()`')


def command_hint(subcommand: str) -> str:
    """How to run a Nadare command in this build (AppImage, Flatpak or ``nadare``)."""
    appimage = os.environ.get("APPIMAGE")
    if sandbox.in_flatpak():
        invocation = f"flatpak run {FLATPAK_ID}"
    elif appimage:
        invocation = shlex.quote(appimage)
    else:
        invocation = "nadare"
    return f"{invocation} {subcommand}"


class ShortcutError(RuntimeError):
    """A shortcut could not be created (for example, Steam is running)."""


# ---------------------------------------------------------------------------
# how to start Nadare
# ---------------------------------------------------------------------------
def launcher_argv(
    environ: Mapping[str, str] | None = None,
    in_flatpak: bool | None = None,
    exe: str | None = None,
) -> list[str]:
    """Return the argv that starts Nadare again (AppImage, Flatpak, PATH, module)."""
    env = os.environ if environ is None else environ
    sandboxed = sandbox.in_flatpak() if in_flatpak is None else in_flatpak
    if sandboxed:
        return ["flatpak", "run", FLATPAK_ID]
    appimage = env.get("APPIMAGE")
    if appimage:
        return [appimage]
    found = shutil.which("nadare")
    if found:
        return [found]
    return [exe or sys.executable, "-m", "nadare"]


def slug(profile: str) -> str:
    """Filesystem-safe lowercase slug for ``profile`` (``"game"`` if empty)."""
    slugged = re.sub(r"[^a-z0-9]+", "-", profile.lower()).strip("-")
    return slugged or "game"


# ---------------------------------------------------------------------------
# Desktop Entry
# ---------------------------------------------------------------------------
def _quote_exec(arg: str) -> str:
    """Quote one ``Exec`` argument per the Desktop Entry spec.

    The quoted argument puts a backslash before ``"``, `````, ``$`` and a backslash; the general
    value escape then doubles that backslash (a single one makes GLib refuse the whole value,
    #2654). Control characters use the value spelling (``\\n``)
    instead of silently changing the path.
    """
    arg = arg.replace("%", "%%")
    if not any(ch in _EXEC_RESERVED or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in arg):
        return arg
    escaped = []
    for ch in arg:
        if ch == "\\":
            escaped.append("\\\\\\\\")
        elif ch == "\n":
            escaped.append("\\n")
        elif ch == "\t":
            escaped.append("\\t")
        elif ch == "\r":
            escaped.append("\\r")
        elif ch in '"`$':
            escaped.append("\\\\" + ch)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            escaped.append(" ")
        else:
            escaped.append(ch)
    return f'"{"".join(escaped)}"'


def _one_line(value: str) -> str:
    """Replace control characters so a value can never start a new key."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", value)


def _value(value: str) -> str:
    """Escape a desktop-entry string value per the spec (backslash only here)."""
    return _one_line(value).replace("\\", "\\\\")


def desktop_entry(
    profile: str,
    title: str,
    argv: list[str],
    icon: str | None = None,
    profiles: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Render a freedesktop entry that launches ``profile`` through Nadare.

    Without an ``icon``: the game's own once :func:`install_desktop_entry` made it (#1876), else
    Nadare's, by the name the host knows it under (a Flatpak exports it as its app ID;
    ``nadare`` resolved to nothing there, rig 2026-11-15).
    """
    if icon is None:
        own = gameicons.existing(profile)
        if own is not None:
            icon = str(own)
        else:
            icon = FLATPAK_ID if sandbox.in_flatpak() or FLATPAK_ID in argv else "nadare"
    exec_args = " ".join(_quote_exec(str(a)) for a in argv)
    exec_line = f"{exec_args} launch -p {_quote_exec(profile)}".strip()
    label = profile_display(profile, {"title": title}, profiles)
    data = (profiles or {}).get(profile)
    kind = str(data.get("backend") or "") if isinstance(data, Mapping) else ""
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={_value(label)}",
        f"Comment={_value(f'Play {label} with Nadare')}",
        f"Keywords={_keywords(profile, kind)}",
        f"Exec={exec_line}",
        f"Icon={icon}",
        "Terminal=false",
        "Categories=Game;",
        f"X-Nadare-Profile={_value(profile)}",
        "StartupNotify=false",
    ]
    return "\n".join(lines) + "\n"


def _keywords(profile: str, kind: str) -> str:
    """``Keywords=`` for a launcher's search: the short name players use (CZN, HSR) (#1876).

    The Name is the full title, so typing "czn" found nothing. Each item is escaped like a
    string value and its ``;`` as ``\\;``, so a profile key cannot add or split an item.
    """
    items: list[str] = []
    for item in (short_name(kind), profile, "Nadare"):
        if item and item.casefold() not in {i.casefold() for i in items}:
            items.append(item)
    return "".join(_value(item).replace(";", "\\;") + ";" for item in items)


def _host_home() -> Path:
    """The desktop user's home, even when HOME points into a Flatpak sandbox."""
    if not sandbox.in_flatpak():
        return Path(os.path.expanduser("~"))
    host_home = os.environ.get("HOST_HOME")
    if host_home:
        return Path(host_home)
    import pwd

    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return Path("/run/host/home")


#: Where Flatpak shows a few host folders it does not share at their own path.
HOST_ROOT = Path("/run/host")


def _visible(path: Path) -> bool:
    """The sandbox sees ``path``'s place: it, or a parent below the top-level folders, exists."""
    top = {Path("/"), Path("/home"), Path("/run"), HOST_ROOT}
    for candidate in (path, *path.parents):
        if candidate in top:
            return False
        if candidate.exists():
            return True
    return False


def _host_path(path: Path) -> Path:
    """Where a host path appears inside the Flatpak sandbox.

    The home folder (and /mnt, /media) are shared at their own paths, so those are used as they
    are. Only a place the sandbox cannot see there is looked up under /run/host: mapping every
    path there sent shortcuts into the sandbox's private scratch space (rig, 2026-11-11).
    """
    if not sandbox.in_flatpak():
        return path
    path = Path(path)
    if not path.is_absolute() or path.is_relative_to(HOST_ROOT) or _visible(path):
        return path
    try:
        mapped = HOST_ROOT / path.relative_to("/")
    except ValueError:
        return path
    return mapped if _visible(mapped) else path


def desktop_dir() -> Path:
    """The user's Desktop directory (XDG when available, else ``~/Desktop``)."""
    flatpak = sandbox.in_flatpak()
    # Prefer the sandbox's XDG view. Some runtimes only have the tool on the host.
    tool = shutil.which("xdg-user-dir")
    use_host = flatpak and not tool
    if use_host:
        tool = sandbox.host_which("xdg-user-dir")
    if tool:
        argv = sandbox.host_argv([tool, "DESKTOP"]) if use_host else [tool, "DESKTOP"]
        try:
            result = subprocess.run(
                argv,
                env=process.child_environ(),
                capture_output=True,
                text=True,
                errors="surrogateescape",
                timeout=5,
                check=False,
            )
            if result.returncode == 0 and result.stdout.strip():
                return _host_path(Path(result.stdout.strip()))
        except (OSError, subprocess.SubprocessError):
            pass
    if flatpak:
        return _host_path(_host_home() / "Desktop")
    return Path(os.path.expanduser("~/Desktop"))


def _applications_dir(applications_dir: str | os.PathLike[str] | None) -> Path:
    if applications_dir is not None:
        return Path(applications_dir)
    if sandbox.in_flatpak():
        base = os.environ.get("HOST_XDG_DATA_HOME") or str(
            _host_home() / ".local" / "share"
        )
        return _host_path(Path(base)) / "applications"
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(base) / "applications"


def applications_dir() -> Path:
    """The folder app-menu entries go in (the host's, under Flatpak)."""
    return _applications_dir(None)


def _atomic_write_bytes(path: Path, data: bytes, mode: int) -> None:
    atomicfile.write(path, data, mode=mode, make_parent=True)


def _atomic_write(path: Path, text: str, mode: int) -> None:
    atomicfile.write(path, text, mode=mode, make_parent=True)


def _owned_profile(path: Path) -> str | None:
    """Return the ``X-Nadare-Profile`` value of a Nadare-owned entry, else None."""
    if not path.name.startswith("nadare-") or not path.name.endswith(".desktop"):
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    for line in lines:
        if line.startswith("X-Nadare-Profile="):
            return line.split("=", 1)[1].replace("\\\\", "\\")
    return None


def install_desktop_entry(
    profile: str,
    title: str,
    *,
    applications_dir: str | os.PathLike[str] | None = None,
    desktop_dir: str | os.PathLike[str] | None = None,
    argv: list[str] | None = None,
    profiles: Mapping[str, Mapping[str, Any]] | None = None,
    menu: bool = True,
) -> list[Path]:
    """Write ``nadare-<slug>.desktop`` to the menu (and optionally the desktop).

    ``menu=False`` writes the desktop entry only (#2342); it needs ``desktop_dir``.
    """
    if not menu and desktop_dir is None:
        raise ValueError("menu=False needs a desktop_dir")
    resolved = list(argv) if argv is not None else launcher_argv()
    _make_icon(profile, profiles)
    text = desktop_entry(profile, title, resolved, profiles=profiles)
    name = f"nadare-{slug(profile)}.desktop"
    dirs = [_applications_dir(applications_dir)] if menu else []
    if desktop_dir is not None:
        dirs.append(Path(desktop_dir))
    for directory in dirs:
        owner = _owned_profile(directory / name)
        if owner is not None and owner != profile:
            # Another profile slugifies the same: keep both with a stable hash.
            digest = hashlib.sha1(profile.encode("utf-8")).hexdigest()[:8]
            name = f"nadare-{slug(profile)}-{digest}.desktop"
            break
        candidate = directory / name
        if owner is None and (candidate.exists() or candidate.is_symlink()):
            # Not Nadare's file: use the hashed name instead of overwriting it.
            digest = hashlib.sha1(profile.encode("utf-8")).hexdigest()[:8]
            name = f"nadare-{slug(profile)}-{digest}.desktop"
            break
    # The fallback is a candidate too, not proof that Nadare owns the file.
    for directory in dirs:
        candidate = directory / name
        if (candidate.exists() or candidate.is_symlink()) and (
            candidate.is_symlink() or _owned_profile(candidate) != profile
        ):
            raise ShortcutError(f"{candidate} belongs to someone else; it was not replaced")
    written = []
    if menu:
        menu_entry = _applications_dir(applications_dir) / name
        _atomic_write(menu_entry, text, 0o644)
        written.append(menu_entry)
    if desktop_dir is not None:
        desk = Path(desktop_dir) / name
        _atomic_write(desk, text, 0o755)
        written.append(desk)
    return written


def remove_desktop_entries(
    profile: str,
    *,
    applications_dir: str | os.PathLike[str] | None = None,
    desktop_dir: str | os.PathLike[str] | None = None,
    menu: bool = True,
    also_check: Path | None = None,
    warnings: list[str] | None = None,
) -> list[Path]:
    """Delete Nadare-owned entries for ``profile``; never touch foreign files.

    ``menu=False`` removes from ``desktop_dir`` only (#2342). The game's icon goes only when no
    entry is left in the app menu, ``desktop_dir`` or ``also_check`` (the desktop folder when
    only the menu entry is removed), and none in Steam.

    An entry that cannot be deleted never keeps the others: with ``warnings`` it is told there,
    else the first error is raised once the rest is gone (#2737).
    """
    dirs = [_applications_dir(applications_dir)] if menu else []
    if desktop_dir is not None:
        dirs.append(Path(desktop_dir))
    still = [_applications_dir(applications_dir)]
    still += [Path(d) for d in (desktop_dir, also_check) if d is not None]
    removed: list[Path] = []
    failed: OSError | None = None
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("nadare-*.desktop")):
            if _owned_profile(path) != profile:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                failed = failed or exc
                if warnings is not None:
                    warnings.append(f"could not remove the shortcut {path}: {exc.strerror or exc}")
                continue
            removed.append(path)
    if removed and not any(owner == profile for _, owner in _entries_in(still)):
        if not _in_steam(profile):
            gameicons.remove(profile)
    if failed is not None and warnings is None:
        raise failed
    return removed


def _make_icon(profile: str, profiles: Mapping[str, Mapping[str, Any]] | None) -> Path | None:
    """Make ``profile``'s icon from its art (#1876); never fails a shortcut."""
    data = (profiles or {}).get(profile)
    if not isinstance(data, Mapping):
        return None
    try:
        return gameicons.write(profile, data)
    except Exception:  # noqa: BLE001 - an icon is a nicety; the shortcut must still be made
        return None


def _write_grid_art(
    path: Path,
    profile: str,
    appid: int,
    profiles: Mapping[str, Mapping[str, Any]] | None,
) -> None:
    """Copy ``profile``'s art into Steam's grid folder (#1953); never fails a shortcut."""
    data = (profiles or {}).get(profile)
    if not isinstance(data, Mapping):
        return
    try:
        art = {
            kind: artwork.resolve_kind(dict(data), kind)
            for kind in ("cover", "hero", "logo", "header")
        }
        steamgrid.write_grid(path, appid, art)
    except Exception as exc:  # noqa: BLE001 - art is a nicety; the shortcut must still be made
        log.debug("no Steam grid art for %s: %s", profile, exc)


def _entries_in(dirs: list[Path]) -> list[tuple[Path, str]]:
    found = []
    for directory in dirs:
        if directory.is_dir():
            for path in sorted(directory.glob("nadare-*.desktop")):
                owner = _owned_profile(path)
                if owner is not None:
                    found.append((path, owner))
    return found


def _in_steam(profile: str) -> bool:
    """``profile`` still has a Steam shortcut (unreadable counts as yes: keep its icon)."""
    try:
        return any(
            _steam_shortcut_profile(entry) == profile
            for path in find_steam_shortcut_files()
            for entry in _read_shortcuts_file(path)
        )
    except Exception:  # noqa: BLE001
        return True


def installed_desktop_entries(
    *,
    applications_dir: str | os.PathLike[str] | None = None,
    desktop_dir: str | os.PathLike[str] | None = None,
) -> list[tuple[Path, str]]:
    """List ``(path, profile)`` for every Nadare-owned entry on disk."""
    dirs = [_applications_dir(applications_dir)]
    if desktop_dir is not None:
        dirs.append(Path(desktop_dir))
    found: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("nadare-*.desktop")):
            owner = _owned_profile(path)
            if owner is None or path in seen:
                continue
            seen.add(path)
            found.append((path, owner))
    return found


def refresh_desktop_entries(
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    applications_dir: str | os.PathLike[str] | None = None,
    desktop_dir: str | os.PathLike[str] | None = None,
    argv: list[str] | None = None,
) -> dict[str, list[Path] | list[str]]:
    """Rewrite existing entries with current data and drop deleted profiles.

    Returns the paths updated/removed plus a warning per entry that could not be written.
    """
    if not profiles:
        # An empty list means the config is missing or unreadable, not that every game was removed.
        return {"updated": [], "removed": [], "warnings": []}
    resolved = list(argv) if argv is not None else launcher_argv()
    dirs: list[tuple[Path, int]] = [(_applications_dir(applications_dir), 0o644)]
    if desktop_dir is not None:
        dirs.append((Path(desktop_dir), 0o755))
    updated: list[Path] = []
    removed: list[Path] = []
    warnings: list[str] = []
    for directory, mode in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("nadare-*.desktop")):
            owner = _owned_profile(path)
            if owner is None:
                continue
            if owner in profiles:
                data = profiles[owner]
                title = str(data.get("title") or owner)
                text = desktop_entry(owner, title, resolved, profiles=profiles)
                try:
                    if path.read_text(encoding="utf-8") != text:
                        _atomic_write(path, text, mode)
                        updated.append(path)
                except OSError as exc:
                    warnings.append(f"could not refresh {path}: {exc}")
            else:
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    warnings.append(f"could not remove {path}: {exc}")
                    continue
                removed.append(path)
    return {"updated": updated, "removed": removed, "warnings": warnings}


_EXEC_KEY = re.compile(r"Exec\s*=\s*")
_VALUE_ESCAPES = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


def _exec_program(entry_text: str) -> str | None:
    """The program an entry's ``Exec`` runs (its first argument), or None when unreadable.

    Undoes :func:`_quote_exec`: first the string-value escapes, then the quoting. Only the
    ``[Desktop Entry]`` group counts (an action's ``Exec`` is not the entry's), and spaces round
    ``=`` are allowed, as the spec says.
    """
    group = None
    for line in entry_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            group = stripped
            continue
        match = _EXEC_KEY.match(line)
        if group == "[Desktop Entry]" and match:
            value = line[match.end() :]
            break
    else:
        return None
    value = re.sub(
        r"\\(.)", lambda m: _VALUE_ESCAPES.get(m.group(1), "\\" + m.group(1)), value
    ).lstrip()
    if not value:
        return None
    if not value.startswith('"'):
        return re.split(r"[ \t]", value, maxsplit=1)[0].replace("%%", "%")
    out: list[str] = []
    index = 1
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            out.append(value[index + 1])
            index += 2
            continue
        if char == '"':
            return "".join(out).replace("%%", "%")
        out.append(char)
        index += 1
    return None


def _host_exists(path: str) -> bool | None:
    """Ask the host whether ``path`` exists (Flatpak); None when it cannot answer."""
    try:
        result = subprocess.run(
            sandbox.host_argv(["test", "-e", path]),
            env=process.child_environ(),
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return {0: True, 1: False}.get(result.returncode)


def _program_missing(program: str | None) -> bool:
    """True only for an absolute path that is gone; ``flatpak`` or a bare name never is.

    The Flatpak sees only some host folders (no ~/Downloads, its own /usr), so a path it cannot
    see is asked about on the host; with no clear answer it is not stale. Guessing "gone" there
    pointed working shortcuts of other builds at the Flatpak (#1876 review).
    """
    if not program or not os.path.isabs(program):
        return False
    try:
        if _host_path(Path(program)).exists():
            return False
    except (OSError, ValueError):
        return False
    if not sandbox.in_flatpak():
        return True
    return _host_exists(program) is False


def repair_stale_desktop_entries(
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    applications_dir: str | os.PathLike[str] | None = None,
    desktop_dir: str | os.PathLike[str] | None = None,
    argv: list[str] | None = None,
) -> dict[str, list[Path] | list[str]]:
    """Point Nadare's entries whose program is gone at the running Nadare (#1876).

    An AppImage replaced by a newer one, or a removed checkout, left every shortcut made from
    it doing nothing. Only an entry whose program no longer exists is rewritten: one that
    starts another build that still works is left alone, so a test build never takes over the
    player's shortcuts. Entries of removed games and foreign files are not touched.
    """
    result: dict[str, list[Path] | list[str]] = {"updated": [], "warnings": []}
    if not profiles:
        return result
    resolved = list(argv) if argv is not None else launcher_argv()
    if not resolved or _program_missing(str(resolved[0])):
        return result  # never swap one broken path for another
    updated: list[Path] = []
    warnings: list[str] = []
    dirs: list[tuple[Path, int]] = [(_applications_dir(applications_dir), 0o644)]
    if desktop_dir is not None:
        dirs.append((Path(desktop_dir), 0o755))
    for directory, mode in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("nadare-*.desktop")):
            if path.is_symlink():
                continue  # never read or rewrite through a link the player made
            owner = _owned_profile(path)
            if owner is None or owner not in profiles:
                continue
            try:
                current = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if not _program_missing(_exec_program(current)):
                continue
            title = str(profiles[owner].get("title") or owner)
            try:
                _atomic_write(path, desktop_entry(owner, title, resolved, profiles=profiles), mode)
            except OSError as exc:
                warnings.append(f"could not repair {path}: {exc}")
                continue
            updated.append(path)
    result["updated"], result["warnings"] = updated, warnings
    return result


# ---------------------------------------------------------------------------
# Steam shortcuts.vdf
# ---------------------------------------------------------------------------
_SHORTCUTS_HEADER = b"\x00shortcuts\x00"


def _read_vdf(path: Path) -> bytes:
    """Read a regular ``shortcuts.vdf``; a FIFO or device is refused, never waited on.

    A symlinked file (dotfile setups) is still followed, as before.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise ShortcutError(f"cannot read {path}: {exc.strerror or exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ShortcutError(f"cannot read {path}: not a regular file")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise ShortcutError(f"cannot read {path}: {exc.strerror or exc}") from exc
    finally:
        os.close(fd)


def _plain_vdf_text(text: str) -> str:
    """A value as it is written: a NUL would end it early and let the rest be read back as
    new keys (a crafted title could add ``LaunchOptions``), so it is dropped (#811).
    """
    return text.replace("\x00", "")


def _cstr(text: str) -> bytes:
    """``text`` as a binary-VDF C string body, preserving non-UTF-8 bytes."""
    return _plain_vdf_text(text).encode("utf-8", errors="surrogateescape")


def _encode_value(key: str, value: Any) -> bytes:
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, Mapping):
        buf = bytearray(b"\x00" + _cstr(key) + b"\x00")
        buf += _encode_map(value)
        buf += b"\x08"
        return bytes(buf)
    if isinstance(value, int):
        return b"\x02" + _cstr(key) + b"\x00" + struct.pack("<i", value)
    return b"\x01" + _cstr(key) + b"\x00" + _cstr(str(value)) + b"\x00"


def _encode_map(mapping: Mapping[str, Any]) -> bytes:
    out = bytearray()
    for key, value in mapping.items():
        out += _encode_value(str(key), value)
    return bytes(out)


def vdf_dumps(shortcuts: list[dict[str, Any]]) -> bytes:
    """Serialise the ``shortcuts`` map to Steam's binary VDF format."""
    out = bytearray(_SHORTCUTS_HEADER)
    for index, entry in enumerate(shortcuts):
        out += b"\x00" + str(index).encode("ascii") + b"\x00"
        out += _encode_map(entry)
        out += b"\x08"
    out += b"\x08"  # end of the "shortcuts" map
    out += b"\x08"  # end of the root map
    return bytes(out)


def _read_cstr(data: bytes, pos: int) -> tuple[str, int]:
    end = data.index(b"\x00", pos)
    # Surrogate escapes round-trip a foreign shortcut's non-UTF-8 bytes unchanged.
    return data[pos:end].decode("utf-8", errors="surrogateescape"), end + 1


def _read_map(data: bytes, pos: int, strict: bool = False) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while pos < len(data):
        kind = data[pos]
        pos += 1
        if kind == 0x08:
            return result, pos
        key, pos = _read_cstr(data, pos)
        if kind == 0x01:
            value, pos = _read_cstr(data, pos)
        elif kind == 0x02:
            value = struct.unpack_from("<i", data, pos)[0]
            pos += 4
        elif kind == 0x00:
            value, pos = _read_map(data, pos, strict)
        else:
            if strict:
                raise ValueError(f"unsupported shortcuts.vdf value type {kind:#x}")
            break
        result[key] = value
    if strict:
        raise ValueError("shortcuts.vdf ends inside a map")
    return result, pos


def vdf_loads(data: bytes, *, strict: bool = False) -> list[dict[str, Any]]:
    """Parse a ``shortcuts.vdf``; empty or unrecognised data yields ``[]``.

    A truncated/corrupt file also yields ``[]`` unless ``strict``: a caller that
    rewrites the file must not mistake corruption for "no shortcuts".
    """
    if not data:
        return []
    raw = bytes(data)
    if not raw.startswith(_SHORTCUTS_HEADER):
        if strict:
            raise ValueError("not a shortcuts.vdf (wrong header)")
        return []
    try:
        pos = len(_SHORTCUTS_HEADER)
        shortcuts: list[dict[str, Any]] = []
        closed = False
        while pos < len(raw):
            kind = raw[pos]
            pos += 1
            if kind == 0x08:
                closed = True
                break
            if kind != 0x00:
                if strict:
                    raise ValueError("unexpected entry in shortcuts.vdf")
                break
            _key, pos = _read_cstr(raw, pos)
            entry, pos = _read_map(raw, pos, strict)
            shortcuts.append(entry)
        if strict and (not closed or raw[pos:] != b"\x08"):
            raise ValueError("shortcuts.vdf does not end with a closed root map")
        return shortcuts
    except (ValueError, struct.error, IndexError, RecursionError):
        # A truncated/corrupt file (including absurdly deep nesting) is
        # "unrecognised data": degrade to [].
        if strict:
            raise ValueError("corrupt shortcuts.vdf") from None
        return []


def steam_running(*, proc_root: str | os.PathLike[str] = "/proc") -> bool:
    """True when this user's Steam client (native or Flatpak) is running.

    The same detector as the config.vdf helpers: a Flatpak wrapper is still Steam, and
    editing shortcuts.vdf while it runs would be overwritten when Steam exits.
    """
    return steamtools.steam_running(proc_root=proc_root)


#: Steam keeps an entry's tags, so this one marks the shortcuts Nadare made (#893).
STEAM_TAG = "Nadare"


def _is_ours(entry: Mapping[str, Any]) -> bool:
    """Whether ``entry`` is a shortcut Nadare made, not just one that ends like one.

    A launch line ending in ``launch -p "<name>"`` is not proof (another launcher can use that
    shape). Entries made since the tag was added carry it; older ones are recognised by what
    they start: Nadare's AppImage, command, Flatpak id or ``-m nadare``.
    """
    tags = entry.get("tags")
    if isinstance(tags, Mapping) and STEAM_TAG in {str(v) for v in tags.values()}:
        return True
    exe = str(entry.get("Exe") or "").strip('"').lower()
    options = str(entry.get("LaunchOptions") or "").lower()
    return (
        "nadare" in os.path.basename(exe)
        or FLATPAK_ID.lower() in options
        or re.search(r"(^|\s)-m\s+nadare(\s|$)", options) is not None
    )


def _steam_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _steam_launch_options(profile: str, argv: list[str]) -> str:
    parts = [str(a) for a in argv[1:]]
    parts += ["launch", "-p", _steam_quote(profile)]
    return " ".join(parts)


def _split_steam_options(entry: Mapping[str, Any]) -> tuple[str, str]:
    """Keep Steam wrappers through the last %command% when repairing our arguments."""
    options = str(entry.get("LaunchOptions") or "")
    # A literal %command% in the profile name is part of the argument.
    launch = _LAUNCH_PROFILE.search(options)
    marker = "%command%"
    at = options.rfind(marker, 0, launch.start() if launch else len(options))
    if at < 0:
        return "", options
    end = at + len(marker)
    return options[:end] + " ", options[end:].lstrip()


def _read_shortcuts_file(path: Path) -> list[dict[str, Any]]:
    """Read and parse an existing shortcuts file, keeping corruption loud."""
    if not path.exists():
        return []
    try:
        return vdf_loads(_read_vdf(path), strict=True)  # never waits on a FIFO (SH-3)
    except ShortcutError:
        raise
    except (ValueError, struct.error) as exc:
        # Never rewrite a file we could not read back: that would drop
        # every shortcut the user already has.
        raise ShortcutError(
            f"{path} is unreadable or corrupt ({exc}); leaving it untouched"
        ) from exc


def _write_shortcuts(path: Path, entries: list[dict[str, Any]]) -> None:
    if path.exists():
        original = _read_vdf(path)
        first = path.with_name(path.name + ".nadare-bak")
        if not first.exists():
            _atomic_write_bytes(first, original, 0o644)
        _atomic_write_bytes(path.with_name(path.name + ".nadare-prev"), original, 0o644)
    # Steam's own file: a link there (dotfile setups) stays a link, as with its config files.
    # The file behind a link, so a linked shortcuts.vdf stays a link (#2673).
    _atomic_write_bytes(Path(os.path.realpath(path)), vdf_dumps(entries), 0o644)


def _steam_target(argv: list[str]) -> tuple[str, str]:
    program = str(argv[0])
    if program == "flatpak":
        if _host_exists("/usr/bin/flatpak"):
            program = "/usr/bin/flatpak"
        return _steam_quote(program), _steam_quote(str(_host_home()))
    return _steam_quote(program), os.path.dirname(program) or "."


def add_steam_shortcut(
    shortcuts_vdf: str | os.PathLike[str],
    profile: str,
    title: str,
    argv: list[str],
    *,
    icon: str = "",
    profiles: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Append a non-Steam-game entry for ``profile``; ``False`` if it exists.

    Without an ``icon``: the game's own, made from its art (#1876), else none (Steam's default).
    """
    if steam_running():
        raise ShortcutError("Steam is running; close it before adding a shortcut")
    if not icon:
        made = _make_icon(profile, profiles)
        icon = str(made) if made is not None else ""
    path = Path(shortcuts_vdf)
    # Fail before waiting for the lock; the authoritative read is repeated under
    # it so an entry added meanwhile is still there when we write.
    _read_shortcuts_file(path)
    with config_lock(path):
        existing = _read_shortcuts_file(path)
        launch_options = _steam_launch_options(profile, argv)
        exe, start_dir = _steam_target(argv)
        plain_title = _plain_vdf_text(profile_display(profile, {"title": title}, profiles))
        for entry in existing:
            # The profile in LaunchOptions plus Nadare's tag is the identity, not the title:
            # a title edit must rename this entry, never add a second one (#W10-F4).
            if _steam_shortcut_profile(entry) != profile:
                continue
            prefix, args = _split_steam_options(entry)
            if (
                entry.get("AppName") == plain_title
                and args == launch_options
                and entry.get("Exe") == exe
                and entry.get("StartDir") == start_dir
                and (not icon or entry.get("icon") == icon)
            ):
                # A shortcut made before grid art (#1953) still gets it; ours is rewritten.
                _write_grid_art(path, profile, _grid_appid(entry), profiles)
                return False
            # Nadare moved, changed title or came from another install method: repair its own
            # entry instead of adding a duplicate (#899, #W10-F4).
            # The id Steam knows it by stays, so a new title keeps its art and play time.
            appid = _pin_appid(entry)
            entry["AppName"] = plain_title
            entry["LaunchOptions"] = prefix + launch_options
            entry["Exe"], entry["StartDir"] = exe, start_dir
            if icon:
                entry["icon"] = icon
            _write_shortcuts(path, existing)
            _write_grid_art(path, profile, appid, profiles)
            return True
        appid = steamgrid.shortcut_appid(exe, plain_title)
        record: dict[str, Any] = {
            # Stored, as Steam reads it: the grid art is named after this id (#1953).
            "appid": _signed32(appid),
            "AppName": plain_title,
            "Exe": exe,
            "StartDir": start_dir,
            "icon": icon,
            "ShortcutPath": "",
            "LaunchOptions": launch_options,
            "IsHidden": 0,
            "AllowDesktopConfig": 1,
            "AllowOverlay": 1,
            "OpenVR": 0,
            "Devkit": 0,
            "DevkitOverrideAppID": 0,
            "LastPlayTime": 0,
            "tags": {"0": STEAM_TAG},
        }
        existing.append(record)
        _write_shortcuts(path, existing)
        _write_grid_art(path, profile, appid, profiles)
        return True


def remove_steam_shortcut(shortcuts_vdf: str | os.PathLike[str], profile: str) -> bool:
    """Drop the non-Steam-game entries ``add_steam_shortcut`` made for ``profile``.

    Returns ``False`` when the file has none. Steam must be closed, as for adding.
    """
    path = Path(shortcuts_vdf)
    _read_shortcuts_file(path)
    with config_lock(path):
        existing = _read_shortcuts_file(path)
        removed = [e for e in existing if _steam_shortcut_profile(e) == profile]
        if not removed:
            return False
        kept = [e for e in existing if _steam_shortcut_profile(e) != profile]
        if steam_running():
            raise ShortcutError(
                f"Steam is running, so the Steam shortcut in {path} was not removed: close Steam "
                "and remove it again."
            )
        _write_shortcuts(path, kept)
        for entry in removed:
            steamgrid.remove_grid(path, _grid_appid(entry))
        return True


def remove_all(
    profile: str, *, desktop_dir: str | os.PathLike[str] | None = None
) -> tuple[list[Path], list[str]]:
    """Remove ``profile``'s menu, desktop and Steam shortcuts: files changed, and warnings."""
    warnings: list[str] = []
    removed = remove_desktop_entries(profile, desktop_dir=desktop_dir, warnings=warnings)
    steam_removed, steam_warnings = remove_steam_shortcuts(profile)
    return removed + steam_removed, warnings + steam_warnings


def remove_steam_shortcuts(profile: str) -> tuple[list[Path], list[str]]:
    """Remove ``profile``'s entry from every Steam ``shortcuts.vdf``.

    Returns the files changed and a warning per file that could not be.
    """
    changed: list[Path] = []
    warnings: list[str] = []
    for path in find_steam_shortcut_files():
        try:
            if remove_steam_shortcut(path, profile):
                changed.append(path)
        except ShortcutError as exc:
            warnings.append(str(exc))
        except OSError as exc:  # a read-only or full drive: the caller goes on (#2737)
            warnings.append(
                f"could not remove the Steam shortcut in {path}: {exc.strerror or exc}"
            )
    if changed and not warnings and not _in_steam(profile):
        if not any(owner == profile for _, owner in installed_desktop_entries()):
            gameicons.remove(profile)
    return changed, warnings


_LAUNCH_PROFILE = re.compile(r'(?:^|\s)launch\s+-p\s+(?:"((?:[^"\\]|\\.)*)"|(\S+))\s*$')


def _steam_unquote(value: str) -> str:
    """Undo the backslash escapes :func:`_steam_quote` adds."""
    return re.sub(r"\\([\\\"])", r"\1", value)


def _steam_shortcut_profile(entry: Mapping[str, Any]) -> str | None:
    """The profile a Nadare Steam shortcut launches, or ``None`` for another entry."""
    match = _LAUNCH_PROFILE.search(str(entry.get("LaunchOptions") or ""))
    if not match or not _is_ours(entry):
        return None
    return _steam_unquote(match.group(1)) if match.group(1) is not None else match.group(2)


def installed_steam_shortcuts() -> list[tuple[Path, str, str]]:
    """List ``(file, profile, title)`` for every Nadare Steam non-Steam entry."""
    found: list[tuple[Path, str, str]] = []
    for path in find_steam_shortcut_files():
        try:
            entries = vdf_loads(_read_vdf(path), strict=True)
        except (ShortcutError, ValueError, struct.error):
            continue
        for entry in entries:
            profile = _steam_shortcut_profile(entry)
            if profile is None:
                continue
            found.append((path, profile, str(entry.get("AppName") or profile)))
    return found


def refresh_steam_shortcuts(
    profiles: Mapping[str, Mapping[str, Any]],
    argv: list[str] | None = None,
    *,
    orphans_only: bool = False,
    repair_stale: bool = False,
) -> dict[str, list[str] | list[Path]]:
    """Update Nadare Steam shortcut titles and drop deleted profiles.

    With ``argv`` (how Nadare starts now), a shortcut of Nadare's that still points at an older
    path is repaired too. ``orphans_only`` (the automatic run at start) only drops entries whose
    game is gone and changes nothing else (#1031). With ``repair_stale`` and ``argv`` it also
    points a shortcut whose program no longer exists at ``argv`` (#1876) and upgrades
    legacy Flatpak entries when running in Flatpak.

    Files that cannot be read or written are reported in ``warnings`` and left
    untouched, as is every file while Steam is running.
    """
    if not profiles:
        # An empty list means the config is missing or unreadable, not that every game was removed.
        return {"updated": [], "removed": [], "warnings": []}
    updated: list[Path] = []
    removed: list[str] = []
    warnings: list[str] = []
    # Never swap one broken path for another; asked once, as in the Flatpak it is a host call.
    can_repair = bool(repair_stale and argv and not _program_missing(str(argv[0])))
    files = find_steam_shortcut_files()
    target = _steam_target(argv) if files and argv and (can_repair or not orphans_only) else None
    for path in files:
        if not path.exists():
            continue  # this account has no non-Steam game yet: nothing to refresh (#2738)
        with config_lock(path):
            try:
                existing = vdf_loads(_read_vdf(path), strict=True)
            except (ShortcutError, ValueError, struct.error) as exc:
                warnings.append(f"could not refresh {path}: {exc}")
                continue
            kept: list[dict[str, Any]] = []
            changed = False
            gone: list[str] = []
            old_ids: list[tuple[int, dict[str, Any], str | None]] = []  # grid art to move (#1953)
            for entry in existing:
                profile = _steam_shortcut_profile(entry)
                if profile is None:
                    kept.append(entry)
                    continue
                if profile not in profiles:
                    changed = True
                    gone.append(profile)
                    old_ids.append((_grid_appid(entry), entry, None))
                    continue
                old_ids.append((_pin_appid(entry), entry, profile))
                if orphans_only:
                    program = _steam_exe(entry)
                    old_flatpak = (
                        argv and argv[0] == program == "flatpak"
                        and (entry.get("Exe"), entry.get("StartDir")) != target
                    )
                    if can_repair and target and (old_flatpak or _program_missing(program)):
                        _point_at(entry, profile, argv, target)
                        changed = True
                    kept.append(entry)
                    continue
                title = _plain_vdf_text(
                    profile_display(profile, profiles[profile], profiles)
                )
                if entry.get("AppName") != title:
                    entry["AppName"] = title
                    changed = True
                if argv and target:
                    if (entry.get("Exe"), entry.get("StartDir")) != target:
                        # The options carry argv[1:] ("-m nadare", "run <app id>"): a new
                        # program with the old options would not start Nadare (#1876).
                        _point_at(entry, profile, argv, target)
                        changed = True
                kept.append(entry)
            if not changed:
                continue
            if steam_running():
                warnings.append(f"Steam is running; close it to refresh {path}")
                continue
            try:
                _write_shortcuts(path, kept)
            except (OSError, ShortcutError) as exc:
                warnings.append(f"could not refresh {path}: {exc}")
                continue
            updated.append(path)
            removed.extend(f"{profile} ({path})" for profile in gone)
            _move_grid_art(path, old_ids, profiles)
    return {"updated": updated, "removed": removed, "warnings": warnings}


def _grid_appid(entry: Mapping[str, Any]) -> int:
    """The id Steam names this shortcut's art by: its stored ``appid`` (Steam writes one in,
    and may pick its own), else the crc Steam computes from ``Exe`` and ``AppName``."""
    stored = entry.get("appid")
    if isinstance(stored, int) and not isinstance(stored, bool) and stored:
        return stored & 0xFFFFFFFF
    return steamgrid.shortcut_appid(str(entry.get("Exe") or ""), str(entry.get("AppName") or ""))


def _pin_appid(entry: dict[str, Any]) -> int:
    """Store the entry's current id before its title or program changes, and return it."""
    appid = _grid_appid(entry)
    entry["appid"] = _signed32(appid)
    return appid


def _signed32(value: int) -> int:
    """``value`` as the signed 32-bit int binary VDF stores."""
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value >= 1 << 31 else value


def _move_grid_art(
    path: Path,
    old_ids: list[tuple[int, dict[str, Any], str | None]],
    profiles: Mapping[str, Mapping[str, Any]],
) -> None:
    """Follow entries whose appid changed with their grid art; drop a removed entry's art."""
    for old, entry, profile in old_ids:
        new = _grid_appid(entry)
        if profile is not None and new == old:
            continue
        steamgrid.remove_grid(path, old)
        if profile is not None:
            _write_grid_art(path, profile, new, profiles)


def _steam_exe(entry: Mapping[str, Any]) -> str | None:
    exe = str(entry.get("Exe") or "")
    if len(exe) >= 2 and exe.startswith('"') and exe.endswith('"'):
        return _steam_unquote(exe[1:-1])
    return exe or None


def _point_at(
    entry: dict[str, Any], profile: str, argv: list[str], target: tuple[str, str]
) -> None:
    """Make a Steam entry start ``profile`` with ``argv`` (program, folder and options)."""
    entry["Exe"], entry["StartDir"] = target
    prefix, _ = _split_steam_options(entry)
    entry["LaunchOptions"] = prefix + _steam_launch_options(profile, argv)


def find_steam_shortcut_files() -> list[Path]:
    """Where every Steam account keeps its ``shortcuts.vdf`` (native and Flatpak), once each.

    The file itself is only there once the account has a non-Steam game.
    """
    home = _host_path(_host_home()) if sandbox.in_flatpak() else Path(
        os.path.expanduser("~")
    )
    roots = [
        home / ".steam" / "steam" / "userdata",
        home / ".local" / "share" / "Steam" / "userdata",
        home
        / ".var"
        / "app"
        / "com.valvesoftware.Steam"
        / ".local"
        / "share"
        / "Steam"
        / "userdata",
    ]
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            userdirs = sorted(root.iterdir())
        except OSError:
            # One unreadable account folder must not hide the readable ones.
            continue
        has_account = any(
            d.name.isdecimal() and d.name != "0" and os.path.isdir(d) for d in userdirs
        )
        for userdir in userdirs:
            if userdir.name == "0" and has_account:
                continue
            try:
                candidate = userdir / "config" / "shortcuts.vdf"
                if not candidate.parent.is_dir():
                    continue
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            found.append(candidate)
    return found


__all__ = [
    "FLATPAK_ID",
    "ShortcutError",
    "add_steam_shortcut",
    "command_hint",
    "desktop_entry",
    "find_steam_shortcut_files",
    "install_desktop_entry",
    "installed_desktop_entries",
    "installed_steam_shortcuts",
    "launcher_argv",
    "applications_dir",
    "refresh_desktop_entries",
    "repair_stale_desktop_entries",
    "refresh_steam_shortcuts",
    "remove_all",
    "remove_desktop_entries",
    "slug",
    "steam_running",
    "vdf_dumps",
    "vdf_loads",
]
