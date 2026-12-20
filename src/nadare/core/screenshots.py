# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game screenshot key and folder: settings, key names, file names and the launch hook.

While a game runs, its screenshot key is bound as a global shortcut on the desktop (KDE's
kglobalaccel, a GNOME custom keybinding, a Sway or Hyprland bind, or an X11 key grab) and
released when the game ends. A key the desktop already uses is taken from its owner for that
time and given back. Every change is written to a journal *before* it is made, so changes left
behind by a crash are undone at the next start (:func:`pending`).

Core does not import Qt: the GUI, or ``nadare launch`` for a game with a key, registers the
provider that binds keys and captures the screen (:func:`register`); without one :func:`hold`
does nothing. Both may run at once, so each journal entry names the process that owns it.
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import json
import logging
import os
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import paths

log = logging.getLogger(__name__)

#: Profile keys. The key is Qt's portable text (``Ctrl+Shift+F12``); empty means off.
KEY = "screenshot_key"
FOLDER = "screenshot_dir"
FORMAT = "screenshot_format"

#: File formats; JPEG at this quality is about a sixth of a PNG of the same game frame.
JPEG, PNG = "jpeg", "png"
FORMATS = (JPEG, PNG)
JPEG_QUALITY = 90

#: Modifiers in Qt's portable text, in Qt's own order. "Num" marks a keypad key.
MODIFIERS = ("Ctrl", "Alt", "Shift", "Meta")
_KEYPAD = "Num"

#: Qt portable names of named keys -> X keysym names (also what GNOME, Sway and Hyprland accept).
_NAMED_KEYSYMS: dict[str, str] = {
    "Esc": "Escape", "Tab": "Tab", "Backtab": "ISO_Left_Tab", "Backspace": "BackSpace",
    "Return": "Return", "Enter": "KP_Enter", "Ins": "Insert", "Del": "Delete",
    "Pause": "Pause", "Print": "Print", "SysReq": "Sys_Req", "Clear": "Clear",
    "Home": "Home", "End": "End", "Left": "Left", "Up": "Up", "Right": "Right", "Down": "Down",
    "PgUp": "Page_Up", "PgDown": "Page_Down", "CapsLock": "Caps_Lock", "NumLock": "Num_Lock",
    "ScrollLock": "Scroll_Lock", "Menu": "Menu", "Help": "Help", "Space": "space",
    **{f"F{n}": f"F{n}" for n in range(1, 36)},
}  # fmt: skip

#: Printable ASCII that is not a letter or digit -> X keysym name.
_PUNCTUATION: dict[str, str] = {
    "!": "exclam", '"': "quotedbl", "#": "numbersign", "$": "dollar", "%": "percent",
    "&": "ampersand", "'": "apostrophe", "(": "parenleft", ")": "parenright",
    "*": "asterisk", "+": "plus", ",": "comma", "-": "minus", ".": "period", "/": "slash",
    ":": "colon", ";": "semicolon", "<": "less", "=": "equal", ">": "greater",
    "?": "question", "@": "at", "[": "bracketleft", "\\": "backslash",
    "]": "bracketright", "^": "asciicircum", "_": "underscore", "`": "grave",
    "{": "braceleft", "|": "bar", "}": "braceright", "~": "asciitilde",
}  # fmt: skip


def keysym_name(key: str, keypad: bool = False) -> str | None:
    """The X keysym name of a Qt portable key name, or ``None`` when it has no known one."""
    if keypad:
        if len(key) == 1 and key.isdigit():
            return f"KP_{key}"
        keypad_names = {"+": "KP_Add", "-": "KP_Subtract", "*": "KP_Multiply",
                        "/": "KP_Divide", ".": "KP_Decimal", ",": "KP_Separator",
                        "=": "KP_Equal"}  # fmt: skip
        if key in keypad_names:
            return keypad_names[key]
    if key in _NAMED_KEYSYMS:
        return _NAMED_KEYSYMS[key]
    if len(key) == 1:
        if key.isascii() and key.isalnum():
            return key.lower()
        if key in _PUNCTUATION:
            return _PUNCTUATION[key]
        return f"U{ord(key.lower()):04X}"  # xkb's name for any Unicode keysym
    return None


@dataclass(frozen=True)
class Combo:
    """One key with its modifiers, from Qt's portable text."""

    modifiers: frozenset[str]
    key: str  # Qt's portable name of the key
    keypad: bool = False

    @property
    def keysym(self) -> str | None:
        """The X keysym name; ``None`` for a key only Qt knows (KDE can still bind it)."""
        return keysym_name(self.key, self.keypad)

    def portable(self) -> str:
        mods = [m for m in MODIFIERS if m in self.modifiers] + ([_KEYPAD] if self.keypad else [])
        return "+".join([*mods, self.key])

    def sym(self) -> str:
        if self.keysym is None:
            raise ValueError(f"{self.portable()} has no X keysym name")
        return self.keysym

    def gnome(self) -> str:
        names = {"Ctrl": "<Control>", "Alt": "<Alt>", "Shift": "<Shift>", "Meta": "<Super>"}
        return "".join(names[m] for m in MODIFIERS if m in self.modifiers) + self.sym()

    def sway(self) -> str:
        names = {"Ctrl": "Ctrl", "Alt": "Mod1", "Shift": "Shift", "Meta": "Mod4"}
        return "+".join([names[m] for m in MODIFIERS if m in self.modifiers] + [self.sym()])

    def hyprland_mods(self) -> str:
        names = {"Ctrl": "CTRL", "Alt": "ALT", "Shift": "SHIFT", "Meta": "SUPER"}
        return " ".join(names[m] for m in MODIFIERS if m in self.modifiers)

    def hyprland_modmask(self) -> int:
        bits = {"Shift": 1, "Ctrl": 4, "Alt": 8, "Meta": 64}
        return sum(bits[m] for m in self.modifiers)

    def x11_modmask(self) -> int:
        bits = {"Shift": 1, "Ctrl": 4, "Alt": 8, "Meta": 64}  # ShiftMask ControlMask Mod1 Mod4
        return sum(bits[m] for m in self.modifiers)


def parse(text: str) -> Combo | None:
    """The single key combo in Qt's portable ``text``, or ``None`` when it is empty or invalid."""
    text = str(text or "").strip()
    if not text or ", " in text:
        return None  # empty, or a multi-key sequence ("Ctrl+K, Ctrl+S")
    if text.endswith("++") or text == "+":  # the key itself is "+"
        mods, key = (text[:-2].split("+") if len(text) > 1 else []), "+"
    else:
        *mods, key = text.split("+")
    keypad = _KEYPAD in mods
    mods = [m for m in mods if m != _KEYPAD]
    if not key or any(m not in MODIFIERS for m in mods) or len(set(mods)) != len(mods):
        return None
    return Combo(frozenset(mods), key, keypad)


def problem(text: str) -> str:
    """Why ``text`` cannot be a screenshot key, or ``""`` when it can (or is empty)."""
    text = str(text or "").strip()
    if not text or parse(text) is not None:
        return ""
    return f"{text} is not a single key: press one key, with or without modifiers."


@dataclass(frozen=True)
class Settings:
    """One game's screenshot settings, as they apply to a launch."""

    profile: str
    title: str
    combo: Combo
    folder: Path
    format: str = JPEG

    @property
    def extension(self) -> str:
        return "jpg" if self.format == JPEG else self.format


def settings_of(profile: str, data: Mapping[str, Any]) -> Settings | None:
    """The screenshot settings of ``profile``, or ``None`` when screenshots are off."""
    combo = parse(str(data.get(KEY) or ""))
    folder = str(data.get(FOLDER) or "").strip()
    if combo is None or not folder:
        return None
    title = str(data.get("title") or "").strip() or profile
    chosen = str(data.get(FORMAT) or JPEG)
    return Settings(profile, title, combo, Path(folder), chosen if chosen in FORMATS else JPEG)


_UNSAFE_NAME = re.compile(r"[^\w.-]+", re.UNICODE)


def file_path(
    folder: Path, title: str, now: datetime | None = None, extension: str = "png"
) -> Path:
    """A new, unused ``<Title>_YYYY_MM_DD_hh_mm_ss.<extension>`` in ``folder``."""
    stem = _UNSAFE_NAME.sub("_", title).strip("._") or "Screenshot"
    stamp = (now or datetime.now()).strftime("%Y_%m_%d_%H_%M_%S")
    candidate = folder / f"{stem}_{stamp}.{extension}"
    number = 2
    while candidate.exists():
        candidate = folder / f"{stem}_{stamp}_{number}.{extension}"
        number += 1
    return candidate


# ---- desktop -------------------------------------------------------------------------------

KDE, GNOME, SWAY, HYPRLAND, X11 = "kde", "gnome", "sway", "hyprland", "x11"


def desktop(env: Mapping[str, str] | None = None) -> str:
    """How a global key is bound on this desktop, or ``""`` when it cannot be."""
    env = os.environ if env is None else env
    from . import steamdeck

    if steamdeck.in_game_mode(env):
        return ""  # gamescope: no global shortcuts; Steam has its own screenshot button
    current = {part.strip().upper() for part in env.get("XDG_CURRENT_DESKTOP", "").split(":")}
    if "KDE" in current:
        return KDE
    if "GNOME" in current:
        return GNOME
    if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return HYPRLAND
    if env.get("SWAYSOCK"):
        return SWAY
    if env.get("DISPLAY"):
        return X11  # an X11 session, or XWayland: then only while an X11 window has focus
    return ""


def wayland_session(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return env.get("XDG_SESSION_TYPE") == "wayland" or bool(env.get("WAYLAND_DISPLAY"))


# ---- journal -------------------------------------------------------------------------------

_JOURNAL_LOCK = threading.Lock()

#: This process's owner id and the open, locked file that says it is alive.
_owner: tuple[str, int] | None = None


def journal_path() -> Path:
    return paths.state_dir() / "screenshot-keys.json"


def _owners_dir() -> Path:
    return paths.state_dir() / "screenshot-keys.owners"


@contextlib.contextmanager
def _journal_locked():
    """Hold the journal against this process's threads and every other Nadare."""
    with _JOURNAL_LOCK:
        path = journal_path().with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _owner_id() -> str:
    """This process's id in the journal; its file stays flock-ed until the process ends.

    A lock, not a pid: two Flatpak runs each have their own pid namespace.
    """
    global _owner
    if _owner is None:
        owner = uuid.uuid4().hex
        folder = _owners_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / owner
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        _owner = (owner, fd)
        atexit.register(path.unlink, missing_ok=True)
    return _owner[0]


def _owner_alive(owner: str) -> bool:
    """Whether another running Nadare holds ``owner``'s lock; a dead owner's file is removed."""
    if _owner is not None and owner == _owner[0]:
        return False  # this process's own entries are its to undo
    if not re.fullmatch(r"[0-9a-f]{32}", owner):
        return False
    path = _owners_dir() / owner
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    path.unlink(missing_ok=True)
    return False


def _read_journal() -> list[dict[str, Any]]:
    try:
        data = json.loads(journal_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def _write_journal(entries: list[dict[str, Any]]) -> None:
    path = journal_path()
    if not entries:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(entries, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def record(entry: Mapping[str, Any]) -> str:
    """Write down how to undo a change about to be made; returns the entry's id."""
    stored = dict(entry)
    stored["id"] = uuid.uuid4().hex
    with _journal_locked():
        stored["owner"] = _owner_id()
        entries = _read_journal()
        entries.append(stored)
        _write_journal(entries)
    return stored["id"]


def forget(entry_id: str) -> None:
    """Drop an entry whose change was undone (or never made)."""
    with _journal_locked():
        _write_journal([e for e in _read_journal() if e.get("id") != entry_id])


def pending() -> list[dict[str, Any]]:
    """Entries left by a run that ended without undoing them, newest first.

    Entries of another Nadare that still runs (the GUI and a shortcut's ``nadare launch``)
    are its live keys, not leftovers.
    """
    with _journal_locked():
        entries = _read_journal()
    return [e for e in reversed(entries) if not _owner_alive(str(e.get("owner") or ""))]


# ---- launch hook ---------------------------------------------------------------------------


class Handle:
    """What :func:`hold` returns; :meth:`release` ends the binding (idempotent)."""

    def __init__(self, release: Callable[[], None] | None = None) -> None:
        self._release = release
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            callback, self._release = self._release, None
        if callback is not None:
            try:
                callback()
            except Exception:  # noqa: BLE001 - must never break the end of a game
                log.warning("could not release the screenshot key", exc_info=True)


_providers: list[Callable[[Settings], Handle | None]] = []


def register(provider: Callable[[Settings], Handle | None]) -> None:
    if provider not in _providers:
        _providers.append(provider)


def unregister(provider: Callable[[Settings], Handle | None]) -> None:
    if provider in _providers:
        _providers.remove(provider)


def hold(backend: Any) -> Handle:
    """Bind ``backend``'s screenshot key until ``handle.release()``; a no-op when it has none."""
    context = getattr(backend, "ctx", None)
    profile = getattr(context, "profile", None)
    name = str(getattr(context, "name", "") or "")
    if not _providers or not name or not isinstance(profile, Mapping):
        return Handle()
    chosen = settings_of(name, profile)
    if chosen is None:
        return Handle()
    for provider in list(_providers):
        try:
            handle = provider(chosen)
        except Exception:  # noqa: BLE001 - a screenshot key must never block Play
            log.warning("screenshot key provider failed", exc_info=True)
            continue
        if handle is not None:
            return handle
    return Handle()


__all__ = [
    "FOLDER",
    "FORMAT",
    "FORMATS",
    "JPEG",
    "JPEG_QUALITY",
    "KEY",
    "PNG",
    "Combo",
    "Handle",
    "Settings",
    "desktop",
    "file_path",
    "forget",
    "hold",
    "parse",
    "pending",
    "problem",
    "record",
    "register",
    "settings_of",
]
