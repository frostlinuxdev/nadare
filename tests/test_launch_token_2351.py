# SPDX-License-Identifier: GPL-3.0-or-later
"""#2351: a second start passes the desktop's launch token to the running window.

Without it the desktop never learns the launch finished (the cursor keeps bouncing) and,
on Wayland, may refuse to bring the running window forward.
"""

from __future__ import annotations

import os
import uuid

import pytest

try:
    from PyQt6.QtWidgets import QApplication  # noqa: F401
except Exception:  # pragma: no cover
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.gui.single_instance import SingleInstance


@pytest.fixture
def name() -> str:
    return f"nadare-test-{os.getpid()}-{uuid.uuid4().hex}"


def test_a_second_start_hands_its_launch_token_to_the_first(qtbot, name):
    primary = SingleInstance(name)
    try:
        assert primary.start() is True
        tokens: list[str] = []
        activations: list[int] = []
        primary.activation_token_received.connect(tokens.append)
        primary.activation_requested.connect(lambda: activations.append(1))

        secondary = SingleInstance(name, activation_token="kwin-1234_ab.cd-EF")
        try:
            assert secondary.start() is False
            qtbot.waitUntil(lambda: tokens == ["kwin-1234_ab.cd-EF"] and bool(activations),
                            timeout=3000)
        finally:
            secondary.close()
    finally:
        primary.close()


def test_a_second_start_without_a_token_sends_none(qtbot, name):
    primary = SingleInstance(name)
    try:
        assert primary.start() is True
        tokens: list[str] = []
        activations: list[int] = []
        primary.activation_token_received.connect(tokens.append)
        primary.activation_requested.connect(lambda: activations.append(1))
        secondary = SingleInstance(name)
        try:
            assert secondary.start() is False
            qtbot.waitUntil(lambda: bool(activations), timeout=3000)
            qtbot.wait(100)
            assert tokens == []
        finally:
            secondary.close()
    finally:
        primary.close()


@pytest.mark.parametrize(
    "payload",
    [b"activation-token:\n", b"activation-token:has space\n", b"activation-token:a\x00b\n",
     b"activation-token:" + b"x" * 300 + b"\n", b"activation-token:ok\nextra"],
)
def test_a_bad_token_message_does_nothing(qtbot, name, payload):
    from PyQt6.QtNetwork import QLocalSocket

    primary = SingleInstance(name)
    try:
        assert primary.start() is True
        seen: list[object] = []
        primary.activation_requested.connect(lambda: seen.append("activate"))
        primary.activation_token_received.connect(seen.append)
        socket = QLocalSocket()
        socket.connectToServer(name)
        assert socket.waitForConnected(1000)
        socket.write(payload)
        socket.flush()
        socket.waitForBytesWritten(1000)
        qtbot.wait(200)
        socket.disconnectFromServer()
        qtbot.wait(100)
        assert seen == []
    finally:
        primary.close()


def test_a_bad_token_is_not_sent(qtbot, name):
    primary = SingleInstance(name)
    try:
        assert primary.start() is True
        tokens: list[str] = []
        activations: list[int] = []
        primary.activation_token_received.connect(tokens.append)
        primary.activation_requested.connect(lambda: activations.append(1))
        secondary = SingleInstance(name, activation_token="bad token\n")
        try:
            assert secondary.start() is False
            qtbot.waitUntil(lambda: bool(activations), timeout=3000)
            qtbot.wait(100)
            assert tokens == []
        finally:
            secondary.close()
    finally:
        primary.close()


def test_the_window_side_sets_the_wayland_token_before_raising(monkeypatch):
    import nadare.gui as gui

    seen: list[str | None] = []
    monkeypatch.delenv("XDG_ACTIVATION_TOKEN", raising=False)
    monkeypatch.setattr(gui, "_activate", lambda window: seen.append(
        os.environ.get("XDG_ACTIVATION_TOKEN")))
    gui._activate_with_token(object(), "tok-1", platform="wayland")
    assert seen == ["tok-1"]


def test_the_window_side_leaves_the_environment_alone_off_wayland(monkeypatch):
    import nadare.gui as gui

    seen: list[str | None] = []
    monkeypatch.delenv("XDG_ACTIVATION_TOKEN", raising=False)
    monkeypatch.setattr(gui, "_activate", lambda window: seen.append(
        os.environ.get("XDG_ACTIVATION_TOKEN")))
    gui._activate_with_token(object(), "tok-1", platform="xcb")
    assert seen == [None]


def test_run_reads_the_token_before_qt_starts_and_wires_the_signal():
    from pathlib import Path

    text = Path("src/nadare/gui/__init__.py").read_text(encoding="utf-8")
    run = text[text.index("def run("):]
    assert run.index("XDG_ACTIVATION_TOKEN") < run.index("_application()")
    assert "activation_token=" in run
    assert "activation_token_received.connect" in run
