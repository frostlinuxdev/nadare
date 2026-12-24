# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A game's run log gets each app log line once, also after the app log could not be written."""

from __future__ import annotations

import logging
import os

import pytest

from nadare.core import logging as nadare_logging


@pytest.fixture(autouse=True)
def _fresh_logging():
    nadare_logging.reset()
    yield
    nadare_logging.reset()


def _mirrors() -> list[logging.Handler]:
    handlers = logging.getLogger(nadare_logging.LOGGER_NAME).handlers
    return [h for h in handlers if isinstance(h, nadare_logging.RunMirrorHandler)]


def test_repeated_setup_without_a_writable_log_keeps_one_mirror(tmp_path, monkeypatch):
    monkeypatch.setattr(nadare_logging, "_parent_writable", lambda path: False)
    for _ in range(4):
        nadare_logging.setup(filename=tmp_path / "nadare.log")
    assert len(_mirrors()) == 1


def test_setup_after_a_failed_write_keeps_one_mirror(tmp_path, monkeypatch, capsys):
    path = tmp_path / "nadare.log"
    log = nadare_logging.setup(filename=path)

    def full(self):
        raise OSError(28, os.strerror(28))

    with monkeypatch.context() as patch:
        patch.setattr(nadare_logging._RotatingFileHandler, "_open", full)
        log.info("lost to a full disk")
    capsys.readouterr()

    nadare_logging.setup(filename=path)
    log.info("written again")

    assert "written again" in path.read_text(encoding="utf-8")
    assert len(_mirrors()) == 1
