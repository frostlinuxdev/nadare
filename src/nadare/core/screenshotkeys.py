# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Global screenshot keys on GNOME, Sway, Hyprland and plain X11 (KDE's is in the GUI).

GNOME, Sway and Hyprland run a command on the key: :func:`trigger_command` is a ``gdbus`` call
back into Nadare. Each binder writes every change to the :mod:`~nadare.core.screenshots`
journal before making it and undoes its changes in reverse order on :meth:`Binder.unbind`.
Inside the Flatpak the desktop's tools run on the host through ``flatpak-spawn --host``.
"""

from __future__ import annotations

import ast
import ctypes
import ctypes.util
import hashlib
import json
import logging
import os
import re
import select
import shlex
import subprocess
import threading
from collections.abc import Callable, Mapping
from typing import Any

from . import process, sandbox, screenshots
from .screenshots import GNOME, HYPRLAND, SWAY, Combo

log = logging.getLogger(__name__)

#: D-Bus address the key's command calls (the screenshot service exports it).
BUS_PATH = "/io/github/frostlinuxdev/Nadare/Screenshots"
BUS_INTERFACE = "io.github.frostlinuxdev.Nadare.Screenshots"

_TIMEOUT = 10


def trigger_command(bus_name: str, profile: str, tool: str = "gdbus") -> str:
    """The command line (``tool`` is gdbus or dbus-send) asking Nadare to capture ``profile``."""
    if tool == "dbus-send":
        argv = ["dbus-send", "--session", "--type=method_call", f"--dest={bus_name}", BUS_PATH,
                f"{BUS_INTERFACE}.Take", f"string:{profile}"]  # fmt: skip
    else:
        argv = ["gdbus", "call", "--session", "--dest", bus_name, "--object-path", BUS_PATH,
                "--method", f"{BUS_INTERFACE}.Take", profile]  # fmt: skip
    return shlex.join(argv)


def _host(argv: list[str], forward: tuple[str, ...] = ()) -> list[str]:
    if not sandbox.in_flatpak():
        return argv
    env = [f"--env={name}={os.environ[name]}" for name in forward if os.environ.get(name)]
    return ["flatpak-spawn", "--host", *env, *argv]


def _run(argv: list[str], forward: tuple[str, ...] = ()) -> subprocess.CompletedProcess | None:
    try:
        result = subprocess.run(
            _host(argv, forward),
            env=process.child_environ(),
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("screenshot key: %s failed: %s", argv[0], exc)
        return None
    if result.returncode != 0:
        log.info(
            "screenshot key: %s exited %s: %s",
            shlex.join(argv),
            result.returncode,
            result.stderr.strip(),
        )
    return result


class BindError(Exception):
    """The key could not be bound; the message is for the player."""


class Binder:
    """Binds one game's key; :meth:`unbind` undoes everything :meth:`bind` did."""

    desktop = ""

    def __init__(self) -> None:
        self._entries: list[tuple[str, dict[str, Any]]] = []

    def _record(self, entry: dict[str, Any]) -> None:
        entry = {"desktop": self.desktop, **entry}
        self._entries.append((screenshots.record(entry), entry))

    def bind(self, combo: Combo, profile: str, command: str) -> None:
        raise NotImplementedError

    def unbind(self) -> None:
        while self._entries:
            entry_id, entry = self._entries.pop()
            try:
                if undo(entry):
                    screenshots.forget(entry_id)
            except Exception:  # noqa: BLE001 - keep the entry for the next start
                log.warning("screenshot key: could not undo %r", entry, exc_info=True)


# ---- GNOME ---------------------------------------------------------------------------------

_MEDIA = "org.gnome.settings-daemon.plugins.media-keys"
_CUSTOM = f"{_MEDIA}.custom-keybinding"
_CUSTOM_ROOT = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
_GNOME_SCHEMAS = (
    "org.gnome.shell.keybindings",
    "org.gnome.desktop.wm.keybindings",
    "org.gnome.mutter.keybindings",
    "org.gnome.mutter.wayland.keybindings",
    _MEDIA,
)
_ACCEL_MODS = {
    "primary": "Ctrl", "control": "Ctrl", "ctrl": "Ctrl", "ctl": "Ctrl",
    "alt": "Alt", "mod1": "Alt", "shift": "Shift", "shft": "Shift",
    "super": "Meta", "mod4": "Meta", "meta": "Meta",
}  # fmt: skip


def _gsettings(*args: str) -> str | None:
    result = _run(["gsettings", *args])
    return result.stdout.strip() if result is not None and result.returncode == 0 else None


def _gvariant(text: str) -> Any:
    """A gsettings value (``['<Super>a']``, ``@as []``, ``'Print'``) as Python, or ``None``."""
    text = re.sub(r"^@\w+\s+", "", text.strip())
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None


def _gvariant_text(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(repr(str(v)) for v in value) + "]" if value else "@as []"
    return repr(str(value))


def gnome_accel(accel: str) -> tuple[frozenset[str], str] | None:
    """``<Shift><Super>Print`` as (modifiers, lower-case keysym)."""
    mods = re.findall(r"<([^>]+)>", accel)
    key = re.sub(r"<[^>]+>", "", accel).strip()
    if not key:
        return None
    names = [_ACCEL_MODS.get(m.lower()) for m in mods]
    if None in names:
        return None
    return frozenset(n for n in names if n), key.lower()


def _same(combo: Combo, accel: str) -> bool:
    return gnome_accel(accel) == (combo.modifiers, combo.sym().lower())


class GnomeBinder(Binder):
    desktop = GNOME

    def bind(self, combo: Combo, profile: str, command: str) -> None:
        listed = _gsettings("get", _MEDIA, "custom-keybindings")
        if listed is None:
            raise BindError("GNOME's keyboard settings (gsettings) could not be read.")
        self._free(combo)
        digest = hashlib.sha1(profile.encode()).hexdigest()[:12]
        path = f"{_CUSTOM_ROOT}nadare-screenshot-{digest}/"
        relocatable = f"{_CUSTOM}:{path}"
        self._record({"op": "custom", "path": path})
        for key, value in (
            ("name", "Nadare: screenshot"),
            ("command", command),
            ("binding", combo.gnome()),
        ):
            if _gsettings("set", relocatable, key, _gvariant_text(value)) is None:
                raise BindError("GNOME refused the screenshot key.")
        current = _gvariant(_gsettings("get", _MEDIA, "custom-keybindings") or "") or []
        if path not in current:
            _gsettings("set", _MEDIA, "custom-keybindings", _gvariant_text([*current, path]))

    def _free(self, combo: Combo) -> None:
        for schema in _GNOME_SCHEMAS:
            listing = _gsettings("list-recursively", schema) or ""
            for line in listing.splitlines():
                parts = line.split(" ", 2)
                if len(parts) == 3:
                    self._free_value(combo, parts[0], parts[1], parts[2])
        for path in _gvariant(_gsettings("get", _MEDIA, "custom-keybindings") or "") or []:
            relocatable = f"{_CUSTOM}:{path}"
            value = _gsettings("get", relocatable, "binding")
            if value is not None:
                self._free_value(combo, relocatable, "binding", value)

    def _free_value(self, combo: Combo, schema: str, key: str, text: str) -> None:
        value = _gvariant(text)
        if isinstance(value, str) and value and _same(combo, value):
            kept: Any = ""
        elif isinstance(value, list) and any(_same(combo, str(v)) for v in value):
            kept = [v for v in value if not _same(combo, str(v))]
        else:
            return
        self._record({"op": "set", "schema": schema, "key": key, "value": text})
        _gsettings("set", schema, key, _gvariant_text(kept))
        log.info("screenshot key: took %s from GNOME's %s %s", combo.portable(), schema, key)


def _undo_gnome(entry: Mapping[str, Any]) -> bool:
    if entry.get("op") == "set":
        return (
            _gsettings("set", str(entry["schema"]), str(entry["key"]), str(entry["value"]))
            is not None
        )
    if entry.get("op") == "custom":
        path = str(entry["path"])
        current = _gvariant(_gsettings("get", _MEDIA, "custom-keybindings") or "")
        if current is None:
            return False
        if path in current:
            kept = [p for p in current if p != path]
            if _gsettings("set", _MEDIA, "custom-keybindings", _gvariant_text(kept)) is None:
                return False
        for key in ("name", "command", "binding"):
            _gsettings("reset", f"{_CUSTOM}:{path}", key)
        return True
    return True


# ---- Sway ----------------------------------------------------------------------------------

_SWAY_MODS = {"ctrl": "Ctrl", "control": "Ctrl", "mod1": "Alt", "alt": "Alt",
              "shift": "Shift", "mod4": "Meta", "super": "Meta"}  # fmt: skip


def _swaymsg(*args: str) -> subprocess.CompletedProcess | None:
    return _run(["swaymsg", *args], forward=("SWAYSOCK",))


def sway_bindings(config: str) -> list[tuple[str, list[str], str]]:
    """Top-level ``bindsym`` lines of a Sway config as (combo, flags, command), variables set."""
    variables: dict[str, str] = {}
    found: list[tuple[str, list[str], str]] = []
    depth = 0
    for raw in config.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if depth == 0:
            words = line.split(None, 2)
            if words[0] == "set" and len(words) == 3 and words[1].startswith("$"):
                variables[words[1]] = words[2]
            elif words[0] == "bindsym" and not line.endswith("{"):
                for name in sorted(variables, key=len, reverse=True):
                    line = line.replace(name, variables[name])
                tokens = line.split()[1:]
                flags: list[str] = []
                while tokens and tokens[0].startswith("--"):
                    flags.append(tokens.pop(0))
                if len(tokens) >= 2:
                    found.append((tokens[0], flags, " ".join(tokens[1:])))
        depth += line.count("{") - line.count("}")
    return found


def _sway_same(combo: Combo, text: str) -> bool:
    *mods, key = text.split("+")
    names = [_SWAY_MODS.get(m.lower()) for m in mods]
    if None in names:
        return False
    return frozenset(names) == combo.modifiers and key.lower() == combo.sym().lower()


class SwayBinder(Binder):
    desktop = SWAY

    def bind(self, combo: Combo, profile: str, command: str) -> None:
        result = _swaymsg("-t", "get_config", "-r")
        if result is None or result.returncode != 0:
            raise BindError("Sway did not answer (swaymsg).")
        try:
            config = str(json.loads(result.stdout).get("config") or "")
        except ValueError:
            config = ""
        for text, flags, bound in sway_bindings(config):
            if _sway_same(combo, text):
                kept = [f for f in flags if f != "--no-warn"]
                again = " ".join(["bindsym", "--no-warn", *kept, text, bound])
                self._record({"op": "rebind", "binding": again})
        self._record({"op": "bind", "combo": combo.sway()})
        done = _swaymsg("--", "bindsym", "--no-warn", combo.sway(), "exec", command)
        if done is None or done.returncode != 0:
            raise BindError("Sway refused the screenshot key.")


def _undo_sway(entry: Mapping[str, Any]) -> bool:
    if entry.get("op") == "bind":
        result = _swaymsg("--", "unbindsym", str(entry["combo"]))
        return result is not None  # not bound any more (a reload) is fine
    if entry.get("op") == "rebind":
        result = _swaymsg("--", str(entry["binding"]))
        return result is not None and result.returncode == 0
    return True


# ---- Hyprland ------------------------------------------------------------------------------

_HYPR_BITS = ((1, "SHIFT"), (2, "CAPS"), (4, "CTRL"), (8, "ALT"), (16, "MOD2"), (32, "MOD3"),
              (64, "SUPER"), (128, "MOD5"))  # fmt: skip
_HYPR_FLAGS = (("locked", "l"), ("release", "r"), ("repeat", "e"), ("non_consuming", "n"),
               ("mouse", "m"))  # fmt: skip


def _hyprctl(*args: str) -> subprocess.CompletedProcess | None:
    return _run(["hyprctl", *args], forward=("HYPRLAND_INSTANCE_SIGNATURE", "XDG_RUNTIME_DIR"))


def _hypr_ok(result: subprocess.CompletedProcess | None) -> bool:
    return result is not None and result.returncode == 0 and result.stdout.strip() == "ok"


class HyprlandBinder(Binder):
    desktop = HYPRLAND

    def bind(self, combo: Combo, profile: str, command: str) -> None:
        listed = _hyprctl("-j", "binds")
        if listed is None or listed.returncode != 0:
            raise BindError("Hyprland did not answer (hyprctl).")
        try:
            binds = json.loads(listed.stdout)
        except ValueError:
            binds = []
        mods = combo.hyprland_mods()
        for bind in binds if isinstance(binds, list) else []:
            if (
                isinstance(bind, dict)
                and not bind.get("submap")
                and bind.get("modmask") == combo.hyprland_modmask()
                and str(bind.get("key", "")).lower() == combo.sym().lower()
            ):
                names = " ".join(n for bit, n in _HYPR_BITS if int(bind["modmask"]) & bit)
                keyword = "bind" + "".join(f for k, f in _HYPR_FLAGS if bind.get(k))
                value = f"{names},{bind['key']},{bind.get('dispatcher', '')},{bind.get('arg', '')}"
                self._record({"op": "rebind", "keyword": keyword, "value": value})
        self._record({"op": "bind", "value": f"{mods},{combo.sym()}"})
        _hyprctl("keyword", "unbind", f"{mods},{combo.sym()}")
        if not _hypr_ok(_hyprctl("keyword", "bind", f"{mods},{combo.sym()},exec,{command}")):
            raise BindError("Hyprland refused the screenshot key.")


def _undo_hyprland(entry: Mapping[str, Any]) -> bool:
    if entry.get("op") == "bind":
        return _hyprctl("keyword", "unbind", str(entry["value"])) is not None
    if entry.get("op") == "rebind":
        return _hypr_ok(_hyprctl("keyword", str(entry["keyword"]), str(entry["value"])))
    return True


# ---- undo ----------------------------------------------------------------------------------

#: How to undo a journal entry, by desktop. The GUI adds KDE's.
UNDO: dict[str, Callable[[Mapping[str, Any]], bool]] = {
    GNOME: _undo_gnome,
    SWAY: _undo_sway,
    HYPRLAND: _undo_hyprland,
}


def undo(entry: Mapping[str, Any]) -> bool:
    """Undo one journal entry; ``False`` keeps it for a later try."""
    handler = UNDO.get(str(entry.get("desktop") or ""))
    return bool(handler(entry)) if handler is not None else False


def undo_pending(current_desktop: str) -> int:
    """Undo what a crashed run left on this desktop; returns how many entries were undone."""
    undone = 0
    for entry in screenshots.pending():
        if entry.get("desktop") != current_desktop:
            continue  # another session's change: undone when that desktop runs Nadare again
        try:
            ok = undo(entry)
        except Exception:  # noqa: BLE001
            log.warning("screenshot key: could not undo %r", entry, exc_info=True)
            ok = False
        if ok:
            screenshots.forget(str(entry.get("id") or ""))
            undone += 1
    if undone:
        log.info("screenshot key: undid %d change(s) left by an earlier run", undone)
    return undone


COMMAND_BINDERS: dict[str, type[Binder]] = {
    GNOME: GnomeBinder,
    SWAY: SwayBinder,
    HYPRLAND: HyprlandBinder,
}


# ---- X11 -----------------------------------------------------------------------------------

_KEY_PRESS = 2
_GRAB_MODE_ASYNC = 1
_LOCK_MASK, _MOD2_MASK = 2, 16  # Caps Lock and Num Lock must not stop the key
_BAD_ACCESS = 10

_ERROR_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


class _XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


def _xlib() -> Any:
    lib = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XStringToKeysym.argtypes = [ctypes.c_char_p]
    lib.XStringToKeysym.restype = ctypes.c_ulong
    lib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.XKeysymToKeycode.restype = ctypes.c_ubyte
    lib.XGrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong,
                             ctypes.c_int, ctypes.c_int, ctypes.c_int]  # fmt: skip
    lib.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong]
    lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.XPending.argtypes = [ctypes.c_void_p]
    lib.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.XConnectionNumber.argtypes = [ctypes.c_void_p]
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XSetErrorHandler.argtypes = [ctypes.c_void_p]
    lib.XSetErrorHandler.restype = ctypes.c_void_p
    return lib


class X11Grab:
    """An X11 key grab on the root window, read on its own thread and its own connection.

    On a Wayland desktop (XWayland) the key only reaches it while an X11 window has focus,
    which a Proton game has unless it runs as a native Wayland window.
    """

    def __init__(self, combo: Combo, on_press: Callable[[], None]) -> None:
        self._combo = combo
        self._on_press = on_press
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._error = ""
        self._thread = threading.Thread(target=self._run, name="screenshot-key", daemon=True)

    def start(self) -> None:
        """Grab the key; raises :class:`BindError` when X11 or another program refuses it."""
        self._thread.start()
        self._ready.wait(5)
        if self._error:
            raise BindError(self._error)

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(2)

    def _run(self) -> None:
        try:
            lib = _xlib()
        except OSError:
            self._fail("X11 is not available (libX11 missing).")
            return
        display = lib.XOpenDisplay(None)
        if not display:
            self._fail("No X11 display to bind the screenshot key on.")
            return
        root = lib.XDefaultRootWindow(display)
        keycode = lib.XKeysymToKeycode(display, lib.XStringToKeysym(self._combo.sym().encode()))
        masks = [
            self._combo.x11_modmask() | extra
            for extra in (0, _LOCK_MASK, _MOD2_MASK, _LOCK_MASK | _MOD2_MASK)
        ]
        refused: list[int] = []

        def on_error(_display: int, event: int) -> int:
            refused.append(ctypes.cast(event, ctypes.POINTER(_XErrorEvent)).contents.error_code)
            return 0

        try:
            if not keycode:
                self._fail(f"This keyboard has no {self._combo.portable()} key.")
                return
            # Process-wide in Xlib: held only while the grab's answer is read.
            handler = _ERROR_HANDLER(on_error)
            previous = lib.XSetErrorHandler(ctypes.cast(handler, ctypes.c_void_p))
            try:
                for mask in masks:
                    lib.XGrabKey(
                        display, keycode, mask, root, 1, _GRAB_MODE_ASYNC, _GRAB_MODE_ASYNC
                    )
                lib.XSync(display, 0)
            finally:
                lib.XSetErrorHandler(previous)
            if refused:
                for mask in masks:
                    lib.XUngrabKey(display, keycode, mask, root)
                lib.XSync(display, 0)
                self._fail(
                    f"Another program already uses {self._combo.portable()}; choose another "
                    "screenshot key or free it in your desktop's keyboard settings."
                    if _BAD_ACCESS in refused
                    else "X11 refused the screenshot key."
                )
                return
            self._ready.set()
            event = ctypes.create_string_buffer(256)  # XEvent is a 192-byte union
            fd = lib.XConnectionNumber(display)
            while not self._stop.is_set():
                select.select([fd], [], [], 0.25)
                while lib.XPending(display):
                    lib.XNextEvent(display, event)
                    if ctypes.c_int.from_buffer(event).value == _KEY_PRESS:
                        try:
                            self._on_press()
                        except Exception:  # noqa: BLE001
                            log.warning("screenshot key handler failed", exc_info=True)
            for mask in masks:
                lib.XUngrabKey(display, keycode, mask, root)
            lib.XSync(display, 0)
        finally:
            lib.XCloseDisplay(display)
            self._ready.set()

    def _fail(self, message: str) -> None:
        self._error = message
        self._ready.set()


__all__ = [
    "BUS_INTERFACE",
    "BUS_PATH",
    "COMMAND_BINDERS",
    "UNDO",
    "BindError",
    "Binder",
    "X11Grab",
    "trigger_command",
    "undo",
    "undo_pending",
]
