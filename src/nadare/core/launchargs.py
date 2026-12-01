# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A profile's Launch arguments: parse, show as text, and keep a game's required ones (#2041)."""

from __future__ import annotations

import ast
import shlex
from collections.abc import Iterable
from typing import Any


def _list_text(text: str) -> list[str] | None:
    """The list an older Settings wrote as Python text (``['-a', 'b']``), else ``None``."""
    if not (text.startswith("[") and text.endswith("]")):
        return None
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return None


def parse(raw: Any) -> list[str]:
    """The arguments a stored value stands for: a list as is, text split like a shell.

    Raises ``ValueError`` on text with an unclosed quote, as :func:`shlex.split` does.
    """
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    if not isinstance(raw, str) or not raw.strip():
        return []
    text = raw.strip()
    repaired = _list_text(text)
    if repaired is not None:
        return repaired
    return shlex.split(text)


def to_text(raw: Any) -> str:
    """The stored value as the shell text the Settings field shows; saving it changes nothing."""
    if isinstance(raw, (list, tuple)):
        return shlex.join(str(item) for item in raw)
    if not isinstance(raw, str):
        return ""
    repaired = _list_text(raw.strip())
    return shlex.join(repaired) if repaired is not None else raw


def _switch(arg: str) -> str:
    return arg.split("=", 1)[0].casefold()


def with_required(required: Iterable[str], user: Iterable[str]) -> list[str]:
    """The game's required arguments, minus any switch the player gives themselves.

    Same switch means the same text before ``=``, ignoring case, so ``-ChannelID=other``
    replaces ``-ChannelID=seasun`` and an argument the player repeats is not doubled.
    """
    given = {_switch(arg) for arg in user}
    return [arg for arg in required if _switch(arg) not in given]
