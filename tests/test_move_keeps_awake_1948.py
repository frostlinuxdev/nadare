# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The computer does not go to sleep while a game or its prefix moves; its screen may."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt6.QtWidgets")
from test_settings_lock_async import _move_setup, _settle, qapp  # noqa: F401 - fixture reuse

from nadare.core import inhibit, pairedmove, pairedstorage, relocate


@pytest.fixture
def holds(monkeypatch):
    seen: list = []

    def provider(reason, screen):
        seen.append((reason, screen))
        return inhibit.InhibitHandle(lambda: seen.append("released"))

    monkeypatch.setattr(inhibit, "_providers", [provider])
    return seen


@pytest.fixture
def setup(tmp_path, qapp, monkeypatch):  # noqa: F811
    page, config, _src, parent, texts = _move_setup(tmp_path, qapp, monkeypatch)
    config.profiles["sample"]["title"] = "Star Game"
    yield page, config, parent, texts
    page.deleteLater()
    qapp.processEvents()


def test_a_move_blocks_sleep_but_not_the_screen(setup, qapp, monkeypatch, holds):  # noqa: F811
    page, config, parent, _texts = setup
    during: list = []
    real = relocate.move_tree

    def move(*args, **kwargs):
        during.extend(holds)
        return real(*args, **kwargs)

    monkeypatch.setattr(relocate, "move_tree", move)
    page.move_button.click()
    _settle(qapp)
    assert config.profiles["sample"]["prefix"] == str(parent / "pfx")
    assert during == [("Moving Star Game", False)]
    assert holds == [("Moving Star Game", False), "released"]


def test_it_ends_when_the_move_fails(setup, qapp, monkeypatch, holds):  # noqa: F811
    page, _config, _parent, texts = setup

    def broken(*args, **kwargs):
        raise relocate.RelocateError("disk full")

    monkeypatch.setattr(relocate, "move_tree", broken)
    page.move_button.click()
    _settle(qapp)
    assert any("disk full" in t for t in texts)
    assert holds == [("Moving Star Game", False), "released"]


def test_the_setting_turns_it_off(setup, qapp, holds):  # noqa: F811
    page, config, parent, _texts = setup
    config.data["inhibit_sleep"] = False
    page.move_button.click()
    _settle(qapp)
    assert config.profiles["sample"]["prefix"] == str(parent / "pfx")
    assert holds == []


def test_a_game_with_a_separate_prefix_does_the_same(
    setup, tmp_path, qapp, monkeypatch, holds  # noqa: F811
):
    page, config, _parent, _texts = setup
    during: list = []

    def execute(*args, **kwargs):
        during.extend(holds)
        raise relocate.RelocateError("stopped here")

    monkeypatch.setattr(pairedmove, "execute", execute)
    step = SimpleNamespace(
        role=pairedstorage.ROLE_PREFIX, source=tmp_path / "a", destination=tmp_path / "b"
    )
    page._run_paired_move(config, "sample", SimpleNamespace(steps=[step]))
    _settle(qapp)
    assert during == [("Moving Star Game", False)]
    assert holds == [("Moving Star Game", False), "released"]
