# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Messages that name the next step name one that exists (#2818)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from _backend_helpers import make_context
from PyQt6.QtWidgets import QMessageBox

from nadare.backends import direct_games
from nadare.gui.main_window import MainWindow


def _window(*, busy=(), predownloading=()):
    return SimpleNamespace(
        _busy=dict.fromkeys(busy, "update"),
        predownloads=SimpleNamespace(is_busy=lambda name: name in predownloading),
        _game_title=lambda name: name.upper(),
    )


@pytest.fixture
def said(monkeypatch):
    texts: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: texts.append(a[2]))
    return texts


def test_remove_says_at_once_that_a_predownload_is_running(said):
    """It was only refused after both questions, the second one about deleting the files."""
    assert MainWindow._removal_waits(_window(predownloading=["g"]), "g")
    assert said == ["G is busy. Stop it first, then remove it."]


def test_another_games_predownload_does_not_matter(said):
    assert not MainWindow._removal_waits(_window(predownloading=["other"]), "g")
    assert said == []


def test_check_files_on_a_cut_off_install_names_the_resume_button(tmp_path, monkeypatch):
    backend = direct_games.DnaBackend(
        make_context(tmp_path, "direct-dna", {"prefix": str(tmp_path / "p")})
    )
    monkeypatch.setattr(backend, "_install_incomplete", lambda: True)
    message = backend.verify()["message"]
    assert "RESUME" in message and "INSTALL" not in message
