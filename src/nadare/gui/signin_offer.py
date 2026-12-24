# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The questions around the one-click sign-in window (:mod:`nadare.core.signin_helper`).

Before a game that needs it signs in, Nadare asks whether to download the window or to keep
signing in through the browser. It asks until a sign-in has worked; only then is the answer
saved (#2573). When the last game that needs it is removed,
Nadare offers to remove the window too. Either way, the answer can be changed later on the Disk
space card: removing the window makes the next sign-in ask again, and a browser answer can be
switched to the window there (#2573).
"""

from __future__ import annotations

import logging

from PyQt6.QtWidgets import QMessageBox, QWidget

from ..core import backends as core_backends
from ..core import diskspace, signin_helper
from ..core.config import Config
from . import i18n

log = logging.getLogger(__name__)

TITLE = "Sign-in window"
QUESTION = (
    "This game signs in on its publisher's page. Nadare can download a sign-in window once "
    "(about {size}) that shows that page, so signing in takes one click. This is the "
    "recommended way.\n\n"
    "Or sign in through your browser: you copy the address the page ends on and paste it "
    "into Nadare. That needs no download, so it suits a slow or metered connection. You can "
    "switch to the window later under Settings, Disk space."
)


def question() -> str:
    return i18n.tr(QUESTION, size=diskspace.human_size(signin_helper.PIN.size))


def uses_signin_window(kind: str) -> bool:
    try:
        return bool(getattr(core_backends.get(kind), "signin_window", False))
    except (core_backends.BackendError, KeyError):
        return False


def ask_download(parent: QWidget | None) -> str | None:
    """``"download"``, ``"paste"``, or ``None`` when the question was closed."""
    box = QMessageBox(parent)
    box.setWindowTitle(i18n.tr(TITLE))
    box.setIcon(QMessageBox.Icon.Question)
    box.setText(question())
    download = box.addButton(
        i18n.tr("Download the window (recommended)"), QMessageBox.ButtonRole.AcceptRole
    )
    paste = box.addButton(i18n.tr("Use my browser"), QMessageBox.ButtonRole.ActionRole)
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(download)
    box.exec()
    clicked = box.clickedButton()
    if clicked is download:
        return "download"
    if clicked is paste:
        return "paste"
    return None


def save_choice(config: Config, choice: str | None) -> None:
    try:
        with config.locked():
            if choice is None:
                config.data.pop(signin_helper.CHOICE_KEY, None)
            else:
                config.data[signin_helper.CHOICE_KEY] = choice
            config.save()
    except OSError as exc:  # the answer still holds for this session
        log.warning("could not save the sign-in window choice: %s", exc)


def confirm_signin(parent: QWidget | None, config: Config, profile: str) -> bool:
    """Ask until a sign-in has worked; ``False`` when the user backed out."""
    kind = str((config.profiles.get(profile) or {}).get("backend") or "")
    if not uses_signin_window(kind) or not signin_helper.offer_needed(config.data):
        return True
    choice = ask_download(parent)
    if choice is None:
        return False
    signin_helper.answer_once(profile, choice)
    return True


def signin_ended(config: Config, profile: str, *, ok: bool) -> None:
    """Save the answer given for this sign-in when it worked; otherwise the next one asks."""
    choice = signin_helper.take_answer(profile)
    if ok and choice is not None:
        save_choice(config, choice)


def forget(config: Config) -> int:
    """Delete the window and the answer, so the next sign-in asks again; the bytes freed."""
    freed = signin_helper.remove()
    save_choice(config, None)
    return freed


def _ask_yes_no(parent: QWidget | None, title: str, text: str) -> bool:
    answer = QMessageBox.question(
        parent,
        title,
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def after_removal(parent: QWidget | None, config: Config, removed_kind: str) -> bool:
    """A game was removed: offer to remove the window when no remaining game needs it."""
    if not uses_signin_window(removed_kind):
        return False
    if any(
        uses_signin_window(str((data or {}).get("backend") or ""))
        for data in config.profiles.values()
    ):
        return False
    size = signin_helper.size_on_disk()
    if size <= 0:
        return False
    text = i18n.tr(
        "No game left in Nadare uses the sign-in window. Remove it too? "
        "This frees {size}. A game added later that needs it asks again.",
        size=diskspace.human_size(size),
    )
    if not _ask_yes_no(parent, i18n.tr(TITLE), text):
        return False
    forget(config)
    return True
