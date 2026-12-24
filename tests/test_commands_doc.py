# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""docs/COMMANDS.md names every supported command, and only commands and options that exist."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from nadare import app

DOC = (Path(__file__).resolve().parents[1] / "docs" / "COMMANDS.md").read_text(encoding="utf-8")
EXAMPLES = sorted(set(re.findall(r"^\| `nadare ([^`]+)`", DOC, re.M)))


def test_every_supported_command_is_there():
    usage = app.build_parser().format_usage()
    supported = set(re.search(r"\{([^}]+)\}", usage).group(1).replace("\n", "").split(","))
    documented = {example.split()[0] for example in EXAMPLES}
    assert documented == {name.strip() for name in supported} - {"gui"}


@pytest.mark.parametrize("example", EXAMPLES)
def test_every_example_is_accepted(example):
    app.build_parser().parse_args(example.split())
