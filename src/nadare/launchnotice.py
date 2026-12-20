# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Say why a game did not start when ``nadare launch`` ran from a shortcut (#1876).

A menu, desktop or Steam shortcut runs ``nadare launch -p <game>`` with ``Terminal=false``, so
a game that is not installed, needs an update or is on hold did nothing at all when clicked:
the reason went to a stderr nobody reads. With no terminal it now also shows a notification.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from .core import i18n, steamdeck
from .core.backends import BackendError

log = logging.getLogger(__name__)

#: How long the Game Mode refusal window stays open before closing itself (#2113).
DIALOG_TIMEOUT_MS = 30_000

#: E-mail addresses must not be written to nadare.log (#2283).
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")


def _sanitize_for_log(message: str) -> str:
    """Keep a refusal one-line and free of e-mail addresses; MaskingFilter scrubs tokens (#2283)."""
    single_line = " ".join(part.strip() for part in message.splitlines() if part.strip())
    return _EMAIL_RE.sub("<redacted>", single_line)


class _HasProfiles(Protocol):
    profiles: Mapping[str, Mapping[str, Any]]


def has_terminal() -> bool:
    """Whether someone can read stderr: false for a menu, desktop or Steam shortcut."""
    try:
        return bool(sys.stderr is not None and sys.stderr.isatty())
    except (OSError, ValueError):
        return False


def in_game_mode(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this launch runs inside Steam's Game Mode (gamescope session)."""
    return steamdeck.in_game_mode(environ)


def has_display(environ: Mapping[str, str] | None = None) -> bool:
    """Whether Qt has a display (or explicit platform plugin) to open a window on."""
    env = os.environ if environ is None else environ
    return bool(
        env.get("QT_QPA_PLATFORM", "").strip()
        or env.get("DISPLAY", "").strip()
        or env.get("WAYLAND_DISPLAY", "").strip()
    )


def show_dialog(title: str, body: str, *, timeout_ms: int = DIALOG_TIMEOUT_MS) -> bool:
    """Show a short-lived OK window for Steam Game Mode, where notifications do not appear."""
    if not has_display():
        return False
    try:
        from PyQt6.QtCore import Qt, QTimer
        from PyQt6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(body)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.setDefaultButton(QMessageBox.StandardButton.Ok)
        timer = QTimer(box)
        timer.setSingleShot(True)
        timer.timeout.connect(box.accept)
        timer.start(max(1, int(timeout_ms)))
        try:
            box.exec()
        finally:
            timer.stop()
        return True
    except Exception:  # noqa: BLE001 - a missing Qt or display must never change the exit code
        log.debug("could not show the launch refusal window", exc_info=True)
        return False


#: Exit code of a launch refused for want of a usable login (CZN, Netmarble sign-in).
LOGIN_REQUIRED_CODE = 3


class UpdateNeeded(BackendError):
    """A published game update the launch does not apply itself (#2282)."""


def with_screenshot_key(backend: Any, run: Callable[[], int]) -> int:
    """``run()`` (the game's launch), serving ``backend``'s screenshot key if it has one.

    A menu or desktop shortcut starts the game through ``nadare launch``, with no Nadare window
    to serve the key.
    """
    from .core import screenshots

    context = getattr(backend, "ctx", None)
    name = str(getattr(context, "name", "") or "")
    profile = getattr(context, "profile", None)
    if (
        not has_display()
        or not screenshots.desktop()
        or not isinstance(profile, Mapping)
        or screenshots.settings_of(name, profile) is None
    ):
        return run()
    try:
        from .gui import screenshots as screenshot_keys
    except Exception:  # noqa: BLE001 - no usable Qt: play without the key
        log.warning("screenshot key for %s unavailable: Qt did not load", name, exc_info=True)
        return run()
    return screenshot_keys.host(run)


def needs_user(exc: BaseException) -> bool:
    """Whether a refused launch waits on the user in Nadare: a login or a pending update."""
    return isinstance(exc, UpdateNeeded) or getattr(exc, "code", None) == LOGIN_REQUIRED_CODE


def open_game_page(name: str) -> bool:
    """Start ``nadare gui --profile <name>`` detached; a running Nadare is raised on it.

    The GUI's single-instance check hands the profile to a Nadare that is already open,
    so this never leaves a second window (#2282 gap 1).
    """
    import subprocess

    from .core import process, shortcuts

    argv = [*shortcuts.launcher_argv(), "gui", "--profile", name]
    try:
        subprocess.Popen(  # noqa: S603 - our own launcher argv and a checked profile name
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=process.child_environ(),
        )
    except OSError as exc:
        log.warning("could not open Nadare on %s: %s", name, exc)
        return False
    log.info("opened Nadare on %s: the launch needs the user", name)
    return True


def refused(
    config: _HasProfiles,
    name: str,
    message: str,
    *,
    code: int | None = None,
    open_game: bool = False,
) -> None:
    """Log the refusal to ``nadare.log`` and notify when no terminal shows stderr (#1876, #2283).

    ``open_game``: the user must act in Nadare (log in, update). In Gaming Mode, where a
    shortcut has no Nadare window, Nadare then opens on the game's page (#2282).
    """
    code_part = f" (code {code})" if code is not None else ""
    log.warning(
        "launch refused for %s%s: %s",
        name or "(unknown)",
        code_part,
        _sanitize_for_log(message),
        extra={"profile": name} if name else None,
    )
    if has_terminal():
        return
    data = config.profiles.get(name) if name else None
    title = str((data or {}).get("title") or name or "The game")
    summary = i18n.translate("{title} did not start", title=title)
    open_page = bool(open_game and name and in_game_mode() and has_display())
    if open_page:
        hint = i18n.translate("Nadare opens on this game's page next.")
    else:
        hint = i18n.translate("Open Nadare for details.")
    body = f"{message}\n{hint}"
    delivered = False
    try:
        from .gui import notify

        delivered = bool(notify.send(summary, body))
    except Exception:  # noqa: BLE001 - a missing Qt or bus must never change the exit code
        log.debug("could not send the launch notification", exc_info=True)
    # Game Mode shows no notifications; on the desktop the window stands in for one that
    # was not delivered, so a refused shortcut launch is never silent (#2283).
    if in_game_mode() or (not delivered and has_display()):
        try:
            show_dialog(summary, body)
        except Exception:  # noqa: BLE001 - a missing Qt or display must never change the exit code
            log.debug("could not show the launch refusal window", exc_info=True)
    if open_page:
        try:
            open_game_page(name)
        except Exception:  # noqa: BLE001 - opening Nadare must never change the exit code
            log.warning("could not open Nadare on %s", name, exc_info=True)


def refused_launch(
    command: str,
    config: _HasProfiles | None,
    name: str | None,
    message: str | None,
    *,
    code: int | None = None,
    open_game: bool = False,
) -> None:
    """:func:`refused` for ``nadare launch`` only; no ``message`` or another command: nothing.

    ``config`` is None when the settings could not be read: the game is named by its key.
    """
    if command == "launch" and message:
        refused(config or _NoProfiles(), name or "", message, code=code, open_game=open_game)


def notice_not_accepted(command: str, config: _HasProfiles, name: str | None, notice: str) -> None:
    """Print the account notice and how to accept it; a shortcut, with no terminal, notifies."""
    print(notice)
    print(
        i18n.translate("rerun with --accept-account-notice to accept the account notice"),
        file=sys.stderr,
    )
    message = i18n.translate("Open Nadare and accept the account notice first.")
    refused_launch(command, config, name, message, code=2)


def log_start(args: Any, version: str) -> None:
    """Record a ``nadare launch`` in nadare.log: shortcut launches have no terminal (#2283)."""
    if getattr(args, "command", "") == "launch":
        raw_name = getattr(args, "profile", None)
        name = raw_name or "(default)"
        log.info(
            "launch start for %s (nadare %s)",
            name,
            version,
            extra={"profile": raw_name} if raw_name else None,
        )


def cli_error(args: Any, message: str, code: int) -> int:
    """Print ``[error] message`` to stderr, notify a shortcut launch, and return ``code``.

    For failures before the settings are read (#2113): the game is named by its key.
    """
    print(f"[error] {message}", file=sys.stderr)
    refused_launch(
        getattr(args, "command", ""), None, getattr(args, "profile", None), message, code=code
    )
    return code


class _NoProfiles:
    profiles: Mapping[str, Mapping[str, Any]] = {}


#: Maximum seconds ``nadare launch`` waits for a DirectBackend update check (#2282).
CLI_UPDATE_CHECK_TIMEOUT = 5.0


def _run_update_check_bounded(backend: Any, timeout: float) -> tuple[bool, Exception | None]:
    """Run ``backend.check_update()`` in a daemon thread with a short time limit (#2282)."""
    import threading

    error: list[Exception] = []

    def _worker() -> None:
        try:
            backend.check_update()
        except Exception as exc:  # noqa: BLE001 - fail open on any check error
            error.append(exc)

    thread = threading.Thread(target=_worker, name="nadare-cli-update-check", daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        return True, None
    return False, (error[0] if error else None)


def check_direct_update(backend: Any, name: str) -> None:
    """Refuse a CLI launch of a DirectBackend game when a newer version is published (#2282).

    Shortcut / SteamOS Gaming Mode launches run ``nadare launch -p <profile>`` with no GUI
    window. Fail open on any network, timeout, feed or version-lookup problem so launch still
    works offline; only a confirmed newer live version stops the launch.
    """
    try:
        message = _direct_update_needed(backend, name)
    except Exception as exc:  # noqa: BLE001 - any error deciding launches the game as before
        log.warning("%s: pre-launch update check failed (%s); launching anyway", name, exc)
        return
    if message:
        raise UpdateNeeded(message)


def _direct_update_needed(backend: Any, name: str) -> str | None:
    """The "Update needed" message for :func:`check_direct_update`, or ``None`` to launch."""
    from .backends.direct import DirectBackend
    from .core import gamefacts, gameversion, storage

    if not isinstance(backend, DirectBackend):
        return
    if storage.check_backend(backend) is not None:
        return
    if not backend.direct_mode() or backend._steam_managed():
        return
    target = backend.direct_target()
    if target is None or not target.is_file() or backend._install_incomplete():
        return
    ctx = getattr(backend, "ctx", None)
    config_data = getattr(getattr(ctx, "config", None), "data", None)
    if isinstance(config_data, dict) and not config_data.get("check_updates", True):
        return
    profile = getattr(ctx, "profile", None)
    game = str(
        (profile.get("title") if isinstance(profile, dict) else "")
        or getattr(backend, "display_name", "")
        or name
    )
    if getattr(backend, "updates_optional", False):
        log.info("%s: pre-launch update check skipped (updates are optional); launching", game)
        return
    record = backend._read_version_file()
    if record is None or not record.get("version"):
        log.info(
            "%s: pre-launch update check skipped (installed version unknown); launching", game
        )
        return
    timed_out, exc = _run_update_check_bounded(backend, CLI_UPDATE_CHECK_TIMEOUT)
    if timed_out:
        log.warning(
            "%s: pre-launch update check timed out after %.1fs; launching anyway",
            game,
            CLI_UPDATE_CHECK_TIMEOUT,
        )
        return
    if exc is not None:
        log.warning("%s: pre-launch update check failed (%s); launching anyway", game, exc)
        return
    try:
        status = backend.status()
        latest_record = backend._read_latest()
    except Exception as status_exc:  # noqa: BLE001 - fail open on status read error
        log.warning(
            "%s: pre-launch update check could not read status (%s); launching anyway",
            game,
            status_exc,
        )
        return
    if status.state != "installed":
        return
    if latest_record is None or not latest_record.get("version"):
        log.info(
            "%s: pre-launch update check could not read latest version; launching anyway", game
        )
        return
    if not gamefacts.update_available(status):
        return
    installed = str(status.version or (status.data or {}).get("version") or "")
    data = status.data or {}
    if data.get("pending_quality") or data.get("pending_voice_packs"):
        # A switched WuWa tier or missing NTE voice packs (#2373) set update_available while
        # the game version is current; only block when a newer version is published (#2282).
        published = str(latest_record["version"])
        if (
            not installed
            or gameversion.versions_equal(installed, published)
            or gameversion.version_older(published, installed)
        ):
            return
        latest = published
    else:
        latest = str((status.data or {}).get("latest_version") or "")
    if not installed or not latest:
        log.info(
            "%s: pre-launch update check could not compare versions; launching anyway", game
        )
        return
    return f"Update needed: open Nadare to update {game} (installed {installed}, latest {latest})"
