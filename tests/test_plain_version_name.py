# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""One check for a version name that may become a folder name."""

from __future__ import annotations

import pytest

from nadare.core import directdl


@pytest.mark.parametrize("value", ["1.7.2", "4.8.0", "1.12.2.3", "v2", "3.2.0-beta+1", "a" * 32])
def test_a_plain_version_name_is_accepted(value: str) -> None:
    assert directdl.plain_version_name(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "../1.0",
        "1.0/../../x",
        "/abs",
        ".hidden",
        "-flag",
        "1.0\\x",
        "1.0 ",
        "1.0\n",
        "a" * 33,
        None,
        1.7,
        b"1.7",
    ],
)
def test_anything_else_is_refused(value: object) -> None:
    assert not directdl.plain_version_name(value)
