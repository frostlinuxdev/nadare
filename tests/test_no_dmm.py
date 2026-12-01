# SPDX-License-Identifier: GPL-3.0-or-later
"""DMM is not part of Nadare.

The DMM store and backend were merged into the b29 line and then dropped before release: no
module, no command, no game kind, no Store panel and no DMM text may come back by accident.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib

from nadare import app
from nadare.core import directkinds

SRC = pathlib.Path(app.__file__).resolve().parent


def test_no_dmm_modules():
    for name in ("nadare.backends.dmm", "nadare.core.dmmstore", "nadare.gui.dmm_store"):
        assert importlib.util.find_spec(name) is None, name


def test_no_dmm_command():
    sub = next(
        a for a in app.build_parser()._actions if a.__class__.__name__ == "_SubParsersAction"
    )
    assert "dmm" not in sub.choices
    for group in (app.COMMANDS, app.KEEP_COMMANDS, app.ADVANCED_COMMANDS):
        assert "dmm" not in group


def test_no_dmm_kind():
    assert all(
        "dmm" not in str(v).lower() for v in directkinds.__dict__.values() if isinstance(v, dict)
    )


def test_no_dmm_in_source_or_strings():
    hits = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*")
        if p.suffix in (".py", ".json")
        and "dmm" in p.read_text(encoding="utf-8", errors="ignore").lower()
    ]
    assert hits == []
    strings = json.loads((SRC / "assets/locales/en.json").read_text(encoding="utf-8"))
    assert not [k for k in strings if "dmm" in k.lower()]
