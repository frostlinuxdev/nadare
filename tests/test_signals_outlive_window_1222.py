# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""An object a background thread emits on does not die with its window.

As a child of the window it was deleted under a running emit, which ended Nadare with a
segmentation fault. Without a parent the thread's own reference keeps it alive.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")
from PyQt6 import sip
from PyQt6.QtWidgets import QApplication

import nadare.gui
from nadare.core.config import Config
from nadare.gui import disk_space_panel, images, store, system_check

GUI = Path(nadare.gui.__file__).parent


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize(
    ("make", "name"),
    [
        (lambda config: images.ImageLoader(), "_signals"),
        (lambda config: store.StorePage(), "_art_signals"),
        (lambda config: disk_space_panel.DiskSpacePanel(), "_signals"),
        (lambda config: disk_space_panel.ProfileFoldersDialog(config, []), "_signals"),
        (lambda config: system_check.SystemCheckDialog(None, {}), "_signals"),
    ],
    ids=["images", "store", "disk space", "removed games", "system check"],
)
def test_the_signals_stay_when_the_window_goes(qapp, tmp_path, monkeypatch, make, name):
    monkeypatch.setattr(
        system_check.QThreadPool, "globalInstance", lambda: type("P", (), {"start": id})
    )
    owner = make(Config.load(tmp_path / "config.json"))
    signals = getattr(owner, name)
    sip.delete(owner)
    assert not sip.isdeleted(signals)


def _signal_classes(tree: ast.Module) -> set[str]:
    """Plain QObject classes that only declare signals."""
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and [ast.unparse(base) for base in node.bases] == ["QObject"]
        and all(isinstance(item, (ast.Assign, ast.Expr)) for item in node.body)
    }


def test_no_signal_object_gets_a_parent():
    trees = {path: ast.parse(path.read_text("utf-8")) for path in GUI.rglob("*.py")}
    names = set().union(*(_signal_classes(tree) for tree in trees.values()))
    assert len(names) >= 6
    with_parent = [
        f"{path.relative_to(GUI)}:{node.lineno}"
        for path, tree in trees.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in names
        and (node.args or node.keywords)
    ]
    assert with_parent == []
