# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The display option of direct-download games whose windows need X11 on Wayland."""

from __future__ import annotations

import dataclasses

from ..core.backends import Option


def says_auto_wayland(option: Option) -> bool:
    return option.key == "display" and ("Auto (Wayland)", "auto") in (option.choices or ())


def x11_display_option(option: Option) -> Option:
    return dataclasses.replace(
        option,
        help="X11 (XWayland) is the default for this game: on native Wayland its windows "
        "misbehave (a sign-in window on another screen, or a blank window). Wayland is there "
        "to try.",
        choices=(("Auto (X11)", "auto"), ("Wayland", "wayland"), ("X11 (XWayland)", "x11")),
    )
