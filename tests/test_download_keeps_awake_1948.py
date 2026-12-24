# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The computer does not go to sleep during a download that was asked for; its screen may."""

from __future__ import annotations

from contextlib import nullcontext

import pytest

pytest.importorskip("PyQt6.QtDBus")
from PyQt6 import QtDBus

from nadare.core import inhibit
from nadare.core.config import Config
from nadare.gui import workers
from nadare.qtbridge import dbus


@pytest.fixture
def holds(monkeypatch):
    seen: list = []

    def provider(reason, screen):
        seen.append((reason, screen))
        return inhibit.InhibitHandle(lambda: seen.append("released"))

    monkeypatch.setattr(inhibit, "_providers", [provider])
    return seen


def _run(tmp_path, monkeypatch, operation, payload=None, *, fail=False, **top):
    config = Config.load(tmp_path / "config.json")
    config.data.update(top)
    config.data["profiles"] = {"g": {"title": "Star Game"}}
    policy = workers.operation_policy
    monkeypatch.setattr(workers, "create", lambda *a, **k: object())
    monkeypatch.setattr(policy, "operation_lock", lambda *a: nullcontext())
    monkeypatch.setattr(policy, "refuse_while_played", lambda *a: None)
    monkeypatch.setattr(policy, "preflight", lambda *a, **k: nullcontext())
    worker = workers.BackendWorker(config, "g", operation, payload=payload)
    ended: list = []
    worker.succeeded.connect(lambda code: ended.append("ok"))
    worker.failed.connect(lambda *a: ended.append("failed"))

    def work(backend):
        if fail:
            raise RuntimeError("broken")
        return 0

    monkeypatch.setattr(worker, "_dispatch", work)
    worker.run()
    assert ended == ["failed" if fail else "ok"]


@pytest.mark.parametrize("operation", ["install", "update", "repair", "predownload"])
def test_a_download_blocks_sleep_but_not_the_screen(tmp_path, monkeypatch, holds, operation):
    _run(tmp_path, monkeypatch, operation)
    assert holds == [("Downloading Star Game", False), "released"]


def test_it_ends_when_the_download_fails(tmp_path, monkeypatch, holds):
    _run(tmp_path, monkeypatch, "install", fail=True)
    assert holds[-1] == "released"


@pytest.mark.parametrize("operation", ["status", "news", "launch", "stop"])
def test_other_work_does_not_block_sleep_here(tmp_path, monkeypatch, holds, operation):
    _run(tmp_path, monkeypatch, operation)
    assert holds == []


def test_an_automatic_update_does_not_keep_the_computer_on(tmp_path, monkeypatch, holds):
    _run(tmp_path, monkeypatch, "update", "automatic")
    assert holds == []


def test_the_setting_turns_it_off(tmp_path, monkeypatch, holds):
    _run(tmp_path, monkeypatch, "install", inhibit_sleep=False)
    assert holds == []


class _Bus:
    def __init__(self):
        self.arguments = None

    def isConnected(self):  # noqa: N802 - Qt's name
        return True

    def call(self, message, mode, timeout):
        self.arguments = message.arguments()
        return QtDBus.QDBusMessage.createError("org.example.No", "no")


def test_the_desktop_is_asked_for_sleep_only(monkeypatch):
    session, system = _Bus(), _Bus()
    flags: list = []
    real = QtDBus.QDBusArgument
    monkeypatch.setattr(
        QtDBus, "QDBusArgument", lambda value, kind: flags.append(value) or real(value, kind)
    )
    monkeypatch.setattr(QtDBus.QDBusConnection, "sessionBus", staticmethod(lambda: session))
    monkeypatch.setattr(QtDBus.QDBusConnection, "systemBus", staticmethod(lambda: system))
    monkeypatch.setattr(inhibit, "_providers", [dbus.hold_portal, dbus.hold_login1])
    inhibit.hold("Downloading X", screen=False)
    assert flags == [inhibit.PORTAL_FLAG_SUSPEND]
    assert system.arguments == ["sleep", "Nadare", "Downloading X", "block"]


@pytest.mark.parametrize(("command", "count"), [("update", 2), ("verify", 0)])
def test_the_command_line_does_the_same(tmp_path, monkeypatch, holds, command, count):
    from nadare import app

    path = tmp_path / "config.json"
    path.write_text('{"active": "g", "profiles": {"g": {"title": "Star Game", "backend": "wine"}}}')
    during: list = []
    monkeypatch.setattr(app.qtbridge, "install", lambda: None)
    monkeypatch.setattr(app, "_run_backend_command", lambda *a: during.extend(holds) or 0)
    assert app.run_cli(["-c", str(path), command, "-p", "g"]) == 0
    assert len(holds) == count
    assert "released" not in during
    if count:
        assert during == [("Downloading Star Game", False)]
