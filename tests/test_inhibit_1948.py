# SPDX-License-Identifier: GPL-3.0-or-later
"""#1948: inhibit sleep and screen idle while a game runs."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

QtCore = pytest.importorskip("PyQt6.QtCore")
QtDBus = pytest.importorskip("PyQt6.QtDBus")

from nadare.core import flatpakgl, inhibit, launchgate, nvidiarestart  # noqa: E402
from nadare.core.backends import BackendError  # noqa: E402
from nadare.core.config import OPTIONAL_TOP_KEYS, TOP_DEFAULTS, Config  # noqa: E402
from nadare.core.events import Cancelled  # noqa: E402


class _FakeReply:
    def __init__(self, *, args=(), error_name="", reply_type=None):
        self._args = list(args)
        self._error_name = error_name
        self._type = (
            reply_type
            if reply_type is not None
            else (
                QtDBus.QDBusMessage.MessageType.ErrorMessage
                if error_name
                else QtDBus.QDBusMessage.MessageType.ReplyMessage
            )
        )

    def type(self):
        return self._type

    def errorName(self):  # noqa: N802 - Qt naming
        return self._error_name

    def arguments(self):
        return list(self._args)


class _FakeBus:
    def __init__(self, handler, *, connected: bool = True):
        self._handler = handler
        self._connected = connected
        self.calls: list[tuple[str, str, str, str, list, object, int]] = []

    def isConnected(self):  # noqa: N802 - Qt naming
        return self._connected

    def call(self, message, mode=None, timeout=-1):
        entry = (
            message.service(),
            message.path(),
            message.interface(),
            message.member(),
            list(message.arguments()),
            mode,
            timeout,
        )
        self.calls.append(entry)
        return self._handler(entry)


class _FakeMessage:
    """A plain stand-in for QDBusMessage.

    PyQt6 raises "unsupported DBus argument type -1" when a test reads a QDBusArgument back
    out of a real message a second time in one process; the real bus never reads it back.
    """

    MessageType = QtDBus.QDBusMessage.MessageType

    def __init__(self, service, path, interface, member):
        self._head = (service, path, interface, member)
        self._args: list = []

    @classmethod
    def createMethodCall(cls, service, path, interface, member):  # noqa: N802 - Qt naming
        return cls(service, path, interface, member)

    def setArguments(self, args):  # noqa: N802 - Qt naming
        self._args = list(args)

    def arguments(self):
        return list(self._args)

    def service(self):
        return self._head[0]

    def path(self):
        return self._head[1]

    def interface(self):
        return self._head[2]

    def member(self):
        return self._head[3]


def _patch_buses(monkeypatch, *, session=None, system=None):
    monkeypatch.setattr(QtDBus, "QDBusMessage", _FakeMessage)
    if session is not None:
        monkeypatch.setattr(
            QtDBus.QDBusConnection, "sessionBus", staticmethod(lambda: session)
        )
    if system is not None:
        monkeypatch.setattr(
            QtDBus.QDBusConnection, "systemBus", staticmethod(lambda: system)
        )


def _portal_bus(
    request_path: str = "/org/freedesktop/portal/desktop/request/1/nadare",
    *,
    close_error: Exception | None = None,
    use_object_path: bool = False,
) -> _FakeBus:
    def handle(entry):
        service, path, iface, member, _args, _mode, _timeout = entry
        if (service, path, iface, member) == (
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Inhibit",
            "Inhibit",
        ):
            ret = QtDBus.QDBusObjectPath(request_path) if use_object_path else request_path
            return _FakeReply(args=[ret])
        if (service, path, iface, member) == (
            "org.freedesktop.portal.Desktop",
            request_path,
            "org.freedesktop.portal.Request",
            "Close",
        ):
            if close_error is not None:
                raise close_error
            return _FakeReply()
        return _FakeReply(error_name="org.freedesktop.DBus.Error.UnknownMethod")

    return _FakeBus(handle)


def _error_bus(error_name: str = "org.freedesktop.DBus.Error.ServiceUnknown") -> _FakeBus:
    return _FakeBus(lambda _entry: _FakeReply(error_name=error_name))


def _login1_pipe_bus():
    """Fake system bus whose login1.Inhibit hands out the read end of a real OS pipe."""
    write_ends: list[int] = []

    def handle(entry):
        service, path, iface, member, _args, _mode, _timeout = entry
        if (service, path, iface, member) == (
            "org.freedesktop.login1",
            "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager",
            "Inhibit",
        ):
            r_fd, w_fd = os.pipe()
            write_ends.append(w_fd)
            ufd = QtDBus.QDBusUnixFileDescriptor(r_fd)
            os.close(r_fd)
            return _FakeReply(args=[ufd])
        return _FakeReply(error_name="org.freedesktop.DBus.Error.UnknownMethod")

    return _FakeBus(handle), write_ends


def _close_fds(fds: list[int]) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def _stub_guards(monkeypatch) -> None:
    monkeypatch.setattr(flatpakgl, "guard_launch", lambda _b: None)
    monkeypatch.setattr(nvidiarestart, "guard_launch", lambda _b: None)
    monkeypatch.setattr(launchgate.execmount, "guard_launch", lambda _b: None)


class _DummyBackend:
    kind = "direct-bd2"
    display_name = "Dummy Game"

    def __init__(self, fn, *, config=None, title="Test Game", name="dummy"):
        self._fn = fn
        if config is not None:
            self.ctx = SimpleNamespace(
                config=config,
                name=name,
                profile={"title": title, "backend": self.kind},
            )

    def launch(self):
        return self._fn()


# ---- unit tests for nadare.core.inhibit -------------------------------------


@pytest.mark.parametrize("use_object_path", [False, True])
def test_portal_present_inhibits_and_closes_idempotently(monkeypatch, use_object_path):
    req_path = "/org/freedesktop/portal/desktop/request/1/tok"
    portal = _portal_bus(req_path, use_object_path=use_object_path)
    system = _error_bus()
    _patch_buses(monkeypatch, session=portal, system=system)

    seen_uints: list[tuple[object, object]] = []
    real_dbus_arg = QtDBus.QDBusArgument

    def record_dbus_arg(value, meta_type):
        seen_uints.append((value, meta_type))
        return real_dbus_arg(value, meta_type)

    monkeypatch.setattr(QtDBus, "QDBusArgument", record_dbus_arg)

    handle = inhibit.hold("Playing Star Game")

    assert len(portal.calls) == 1
    assert system.calls == []  # portal won; logind must not be called
    service, path, iface, member, args, mode, timeout = portal.calls[0]
    assert (service, path, iface, member) == (
        "org.freedesktop.portal.Desktop",
        "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Inhibit",
        "Inhibit",
    )
    assert args[0] == ""
    assert isinstance(args[1], real_dbus_arg)
    assert seen_uints == [(12, QtCore.QMetaType.Type.UInt.value)]  # idle(8) | suspend(4)
    assert args[2] == {"reason": "Playing Star Game"}
    assert mode == QtDBus.QDBus.CallMode.Block
    assert timeout > 0

    handle.release()
    assert len(portal.calls) == 2
    assert portal.calls[1][:4] == (
        "org.freedesktop.portal.Desktop",
        req_path,
        "org.freedesktop.portal.Request",
        "Close",
    )

    # Idempotent: a second release does not send another Close.
    handle.release()
    assert len(portal.calls) == 2


def test_portal_missing_falls_back_to_login1_and_closes_fd(monkeypatch):
    portal = _error_bus("org.freedesktop.DBus.Error.ServiceUnknown")
    system, write_ends = _login1_pipe_bus()
    _patch_buses(monkeypatch, session=portal, system=system)

    try:
        handle = inhibit.hold("Playing Game")

        assert len(portal.calls) == 1
        assert len(system.calls) == 1
        service, path, iface, member, args, mode, timeout = system.calls[0]
        assert (service, path, iface, member) == (
            "org.freedesktop.login1",
            "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager",
            "Inhibit",
        )
        assert args == ["sleep:idle", "Nadare", "Playing Game", "block"]
        assert mode == QtDBus.QDBus.CallMode.Block
        assert timeout > 0

        # The read end of the pipe is still open while the handle is held.
        assert len(write_ends) == 1
        assert os.write(write_ends[0], b"a") == 1

        # Releasing closes the inhibitor fd.
        handle.release()
        with pytest.raises(BrokenPipeError):
            os.write(write_ends[0], b"b")

        # Idempotent: a second release never raises (no double-close).
        handle.release()
    finally:
        _close_fds(write_ends)


def test_neither_bus_available_returns_noop_and_debug_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger="nadare.core.inhibit"):
        handle = inhibit.hold("Playing Game")
        handle.release()
        handle.release()
    assert any("inhibit" in rec.message.lower() for rec in caplog.records)


def test_hold_and_release_never_raise_on_bus_errors(monkeypatch):
    def boom(_entry):
        raise RuntimeError("bus exploded")

    _patch_buses(monkeypatch, session=_FakeBus(boom), system=_FakeBus(boom))
    handle = inhibit.hold("Playing Game")
    handle.release()

    portal = _portal_bus(close_error=RuntimeError("close failed"))
    _patch_buses(monkeypatch, session=portal, system=_error_bus())
    handle2 = inhibit.hold("Playing Game")
    handle2.release()  # must swallow close_error
    handle2.release()
    assert len(portal.calls) == 2


def test_conftest_blocks_real_system_bus():
    assert "_no_real_session_bus" in QtDBus.QDBusConnection.systemBus.__qualname__
    assert not QtDBus.QDBusConnection.systemBus().isConnected()


# ---- launch path tests (launchgate.play) ------------------------------------


def test_launchgate_holds_portal_during_game_and_closes_after(monkeypatch):
    _stub_guards(monkeypatch)
    portal = _portal_bus()
    system = _error_bus()
    _patch_buses(monkeypatch, session=portal, system=system)
    seen_during_run: list[str] = []

    def run_game():
        seen_during_run.extend(call[3] for call in portal.calls)
        return 0

    assert launchgate.play(_DummyBackend(run_game)) == 0
    assert seen_during_run == ["Inhibit"]
    assert [call[3] for call in portal.calls] == ["Inhibit", "Close"]
    assert system.calls == []


def test_launchgate_falls_back_to_login1_and_closes_fd_after(monkeypatch):
    _stub_guards(monkeypatch)
    portal = _error_bus()
    system, write_ends = _login1_pipe_bus()
    _patch_buses(monkeypatch, session=portal, system=system)

    def run_game():
        assert len(write_ends) == 1
        assert os.write(write_ends[0], b"1") == 1  # held while running
        return 0

    try:
        assert launchgate.play(_DummyBackend(run_game)) == 0
        with pytest.raises(BrokenPipeError):
            os.write(write_ends[0], b"2")  # closed after game exits
    finally:
        _close_fds(write_ends)


def test_launchgate_works_when_neither_bus_is_present(monkeypatch):
    _stub_guards(monkeypatch)
    ran = []

    def run_game():
        ran.append(True)
        return 7

    assert launchgate.play(_DummyBackend(run_game)) == 7
    assert ran == [True]


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: RuntimeError("game crashed"),
        lambda: Cancelled(),
        lambda: BackendError("stopped"),
    ],
    ids=["runtime_error", "cancelled_stop", "backend_error"],
)
def test_launchgate_exception_still_releases(monkeypatch, exc_factory):
    _stub_guards(monkeypatch)
    portal = _portal_bus()
    _patch_buses(monkeypatch, session=portal, system=_error_bus())

    def fail_game():
        assert [call[3] for call in portal.calls] == ["Inhibit"]
        raise exc_factory()

    with pytest.raises((RuntimeError, Cancelled, BackendError)):
        launchgate.play(_DummyBackend(fail_game))
    assert [call[3] for call in portal.calls] == ["Inhibit", "Close"]


def test_launchgate_setting_off_calls_nothing(monkeypatch, tmp_path: Path):
    _stub_guards(monkeypatch)
    portal = _portal_bus()
    system, write_ends = _login1_pipe_bus()
    _patch_buses(monkeypatch, session=portal, system=system)

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"inhibit_sleep": False, "profiles": {}}), encoding="utf-8")
    cfg = Config.load(cfg_path)
    assert cfg.data["inhibit_sleep"] is False

    ran = []
    backend = _DummyBackend(lambda: ran.append(True) or 0, config=cfg)
    try:
        assert launchgate.play(backend) == 0
        assert ran == [True]
        assert portal.calls == []
        assert system.calls == []
    finally:
        _close_fds(write_ends)


def test_launchgate_refused_check_does_not_inhibit(monkeypatch):
    _stub_guards(monkeypatch)
    portal = _portal_bus()
    _patch_buses(monkeypatch, session=portal, system=_error_bus())

    def refuse(_b):
        raise BackendError("blocked")

    monkeypatch.setattr(flatpakgl, "guard_launch", refuse)
    with pytest.raises(BackendError):
        launchgate.play(_DummyBackend(lambda: 0))
    assert portal.calls == []


# ---- setting declaration, coercion, upgrade safety and Settings UI ----------


def test_inhibit_sleep_config_default_optional_and_coercion(tmp_path: Path):
    assert TOP_DEFAULTS["inhibit_sleep"] is True
    assert "inhibit_sleep" in OPTIONAL_TOP_KEYS

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"inhibit_sleep": "false", "profiles": {}}), encoding="utf-8")
    assert Config.load(path).data["inhibit_sleep"] is False


def test_inhibit_sleep_settings_switch_and_upgrade_safety(tmp_path: Path):
    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    from nadare.gui.settings import SettingsPage

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"schema": 1, "profiles": {"g": {"backend": "direct-bd2"}}}),
        encoding="utf-8",
    )
    cfg = Config.load(path)
    page = SettingsPage()
    try:
        page.load(cfg, "g")
        assert page.inhibit_sleep.isChecked() is True
        # Saving an unrelated setting keeps inhibit_sleep absent in old configs.
        page.notify_when_done.setChecked(not page.notify_when_done.isChecked())
        page.save()
        assert "inhibit_sleep" not in json.loads(path.read_text(encoding="utf-8"))

        # Explicitly turning it off persists False.
        cfg = Config.load(path)
        page.load(cfg, "g")
        page.inhibit_sleep.setChecked(False)
        page.save()
        assert json.loads(path.read_text(encoding="utf-8"))["inhibit_sleep"] is False
        assert Config.load(path).data["inhibit_sleep"] is False
    finally:
        page.deleteLater()
        qapp.processEvents()


def test_portal_wire_signature_on_private_dbus(tmp_path: Path):
    """A strict portal service on a private session bus accepts Inhibit(sua{sv}) and Close()."""
    if shutil.which("dbus-run-session") is None:
        pytest.skip("dbus-run-session is not installed")

    src = str(Path(__file__).resolve().parents[1] / "src")
    service_py = textwrap.dedent(
        """
        from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtClassInfo, pyqtSlot
        from PyQt6.QtDBus import QDBusAbstractAdaptor, QDBusConnection, QDBusObjectPath

        app = QCoreApplication([])

        @pyqtClassInfo("D-Bus Interface", "org.freedesktop.portal.Request")
        class ReqAdaptor(QDBusAbstractAdaptor):
            @pyqtSlot()
            def Close(self):
                print("CLOSED", flush=True)

        req_obj = QObject()
        ReqAdaptor(req_obj)

        @pyqtClassInfo("D-Bus Interface", "org.freedesktop.portal.Inhibit")
        class PortalAdaptor(QDBusAbstractAdaptor):
            @pyqtSlot(str, "uint", "QVariantMap", result="QDBusObjectPath")
            def Inhibit(self, window, flags, options):
                print(f"INHIBIT|{window}|{flags}|{options.get('reason', '')}", flush=True)
                return QDBusObjectPath("/org/freedesktop/portal/desktop/request/1/tok")

        portal_obj = QObject()
        PortalAdaptor(portal_obj)
        bus = QDBusConnection.sessionBus()
        assert bus.registerService("org.freedesktop.portal.Desktop")
        assert bus.registerObject("/org/freedesktop/portal/desktop", portal_obj)
        assert bus.registerObject("/org/freedesktop/portal/desktop/request/1/tok", req_obj)
        print("READY", flush=True)
        QTimer.singleShot(8000, app.quit)
        app.exec()
        """
    )
    client_py = textwrap.dedent(
        """
        from nadare import qtbridge
        from nadare.core import inhibit
        qtbridge.install()  # as run_cli does (#2322 architecture 8)
        handle = inhibit.hold("Playing Wire Test")
        handle.release()
        handle.release()
        print("DONE", flush=True)
        """
    )
    (tmp_path / "service.py").write_text(service_py, encoding="utf-8")
    (tmp_path / "client.py").write_text(client_py, encoding="utf-8")
    script = (
        f'"{sys.executable}" service.py > service.log 2>&1 &\n'
        "for i in $(seq 50); do grep -q READY service.log && break; sleep 0.1; done\n"
        f'"{sys.executable}" client.py\n'
        "sleep 0.2; kill $(jobs -p) 2>/dev/null; wait\n"
    )
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=src)
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    done = subprocess.run(
        ["dbus-run-session", "--", "bash", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    service_log = (tmp_path / "service.log").read_text(encoding="utf-8")
    if "READY" not in service_log:
        pytest.skip(f"no private session bus here: {service_log[-300:]}")
    assert "DONE" in done.stdout, done.stdout + done.stderr
    assert "INHIBIT||12|Playing Wire Test" in service_log, service_log
    assert service_log.splitlines().count("CLOSED") == 1, service_log
