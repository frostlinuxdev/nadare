# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811 - tests take the fixtures imported below as arguments
"""#2283: refused shortcut launches write to nadare.log and explain locked keyrings.

1. A CLI ``nadare launch`` appends to ``nadare.log`` (start with profile & version, and any
   refusal with reason code and message) without ever logging secrets, tokens or e-mail addresses.
2. When Remember me is on, no sealed copy exists, and the keyring cannot be read (locked or no
   Secret Service from a Steam-started process), both Mongil and CZN tell the user to open Nadare
   once to finish moving the saved sign-in, instead of only "Log in first".
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _backend_helpers import make_context, make_jwt, write_exe
from _czn_test_helpers import (  # noqa: F401 - pytest fixtures, found by name
    SENTINEL,
    _auth_runner,
    _cred_backend,
    _reset_czn_process_state,
    make_backend_context,
)
from _parts_patch import patch_everywhere

from nadare import __version__, app, launchnotice
from nadare.backends import direct, nmlogin
from nadare.backends import winegame as wg
from nadare.backends.czn import backend as czn_backend
from nadare.core import logging as nadare_logging
from nadare.core import netmarble as nm
from nadare.core import sandbox, sealed, steamdeck
from nadare.core import secrets as core_secrets
from nadare.core.backends import BackendError
from nadare.core.config import Config


class _FakeCreds:
    """Stands in for ``systemd-creds``: tags text with the credential name."""

    def __init__(self, *, works: bool = True) -> None:
        self.works = works

    def __call__(self, argv, *, input=None, **kwargs):  # noqa: A002 - subprocess's name
        if not self.works:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unsupported")
        name = next(a for a in argv if a.startswith("--name="))[len("--name=") :]
        if "encrypt" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=f"SEALED|{name}|{input}", stderr="")
        tag, sealed_name, text = (input or "").split("|", 2)
        if tag != "SEALED" or sealed_name != name:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="bad name")
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")


class _LockedKeyring:
    def get_password(self, service, account):
        raise RuntimeError("keyring is locked")

    def set_password(self, service, account, value):
        raise RuntimeError("keyring is locked")

    def delete_password(self, service, account):
        raise RuntimeError("keyring is locked")


class _EmptyKeyring:
    def get_password(self, service, account):
        return None

    def set_password(self, service, account, value):
        pass

    def delete_password(self, service, account):
        pass


@pytest.fixture
def creds(tmp_path, monkeypatch):
    fake = _FakeCreds()
    monkeypatch.setattr(sealed, "_run", fake)
    monkeypatch.setattr(sealed, "_available", None)
    monkeypatch.setattr(sealed, "folder", lambda: tmp_path / "sealed")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(steamdeck, "in_game_mode", lambda environ=None: False)
    return fake


@pytest.fixture(autouse=True)
def _fresh_nmlogin():
    nmlogin.reset_process_state()
    yield
    nmlogin.reset_process_state()


def _make_mongil(tmp_path: Path, profile: dict | None = None, name: str = "mongil"):
    values = {"prefix": str(tmp_path / "pfx"), **(profile or {})}
    backend = direct.MongilBackend(make_context(tmp_path, "direct-mongil", values, name))
    write_exe(backend.install_dir() / "STARDIVE.exe", "MZ")
    return backend


def _sample_session() -> nm.Session:
    return nm.Session(
        token=make_jwt("P77"),
        expires_at=int(time.time()) + 3600,
        player_id="P77",
        device_key="0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d",
        name="Cat",
    )


def _config_file(tmp_path: Path, profile: str = "mongil", title: str = "Mongil: Star Dive") -> Path:
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.add_profile(profile, backend="wine", title=title)
    cfg.save()
    return path


class _BackendDouble:
    def __init__(
        self, *, action=None, needs_notice: bool = False, account_notice: str = ""
    ) -> None:
        self._action = action
        self._needs_notice = needs_notice
        self.account_notice = account_notice

    def requires_notice_ack(self) -> bool:
        return self._needs_notice

    def launch(self) -> int:
        if self._action is not None:
            return self._action()
        return 0


# ---- 1. CLI launch writes start & refusal to nadare.log --------------------------------
def test_cli_launch_refused_login_required_writes_nadare_log_in_subprocess(tmp_path):
    """A shortcut launch refused with LOGIN_REQUIRED leaves start + refusal in nadare.log."""
    cfg = _config_file(tmp_path, "mongil", "Mongil: Star Dive")
    state_home = tmp_path / "state"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM", "DBUS_SESSION_BUS_ADDRESS")
    }
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    env["HOME"] = str(tmp_path / "home")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "cfg")
    env["XDG_DATA_HOME"] = str(tmp_path / "data")
    env["XDG_STATE_HOME"] = str(state_home)
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    env["NADARE_NO_KEYRING"] = "1"
    env["NADARE_ASSUME_NOTICES"] = "1"

    script = (
        "import sys\n"
        "from nadare import app, launchnotice\n"
        "from nadare.backends import nmlogin\n"
        "from nadare.core.backends import BackendError\n"
        "class _B:\n"
        "    def requires_notice_ack(self): return False\n"
        "    def launch(self): raise BackendError(nmlogin.LOGIN_REQUIRED, 3)\n"
        "app.create_backend = lambda *a, **k: _B()\n"
        "launchnotice.has_terminal = lambda: False\n"
        f"sys.exit(app.run_cli(['-c', {str(cfg)!r}, 'launch', '-p', 'mongil']))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert done.returncode == 3, f"expected 3, got {done.returncode}: {done.stderr}"

    log_file = state_home / "nadare" / "logs" / "nadare.log"
    assert log_file.is_file(), "nadare.log was not created for a refused shortcut launch"
    text = log_file.read_text(encoding="utf-8")
    assert "mongil" in text
    assert __version__ in text
    assert "code 3" in text
    assert nmlogin.LOGIN_REQUIRED in text


def test_cli_launch_refusal_never_logs_secrets_or_emails(tmp_path, monkeypatch):
    """Secrets, tokens and e-mail addresses in a refusal message must never land in nadare.log."""
    cfg = _config_file(tmp_path, "mongil")
    jwt = make_jwt("P99")
    email = "alice.player@example.com"
    secret = "super_secret_token_987654321"
    msg = f"Login failed for {email}: token={secret} jwt={jwt}"
    backend = _BackendDouble(action=lambda: (_ for _ in ()).throw(BackendError(msg, 3)))
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    from nadare.gui import notify

    monkeypatch.setattr(notify, "send", lambda *a, **k: True)

    assert app.run_cli(["-c", str(cfg), "launch", "-p", "mongil"]) == 3
    text = nadare_logging.log_path().read_text(encoding="utf-8")
    assert "mongil" in text
    assert "code 3" in text
    assert email not in text
    assert secret not in text
    assert jwt not in text


def test_cli_launch_refusal_logs_even_with_terminal(tmp_path, monkeypatch):
    """A terminal suppresses the desktop notification, but nadare.log still gets the refusal."""
    cfg = _config_file(tmp_path, "mongil")
    backend = _BackendDouble(
        action=lambda: (_ for _ in ()).throw(BackendError(nmlogin.LOGIN_REQUIRED, 3))
    )
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: True)

    assert app.run_cli(["-c", str(cfg), "launch", "-p", "mongil"]) == 3
    text = nadare_logging.log_path().read_text(encoding="utf-8")
    assert "mongil" in text
    assert __version__ in text
    assert "code 3" in text
    assert nmlogin.LOGIN_REQUIRED in text


def test_cli_launch_early_refusals_write_nadare_log(tmp_path, monkeypatch):
    """Missing config and unaccepted account notice refusals also leave a trace in nadare.log."""
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    from nadare.gui import notify

    monkeypatch.setattr(notify, "send", lambda *a, **k: True)

    missing = tmp_path / "missing.json"
    assert app.run_cli(["-c", str(missing), "launch", "-p", "mongil"]) == 2
    text = nadare_logging.log_path().read_text(encoding="utf-8")
    assert "mongil" in text
    assert "code 2" in text
    assert "config file not found" in text


# ---- 2. Better message when the saved sign-in cannot be read ---------------------------
def test_mongil_locked_keyring_no_sealed_remember_on_gives_open_nadare_message(
    tmp_path, monkeypatch, creds
):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: _LockedKeyring())
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: True)
    b = _make_mongil(tmp_path, {"remember_me": True})

    with pytest.raises(BackendError) as ei:
        b.launch()
    msg = str(ei.value)
    assert ei.value.code == 3
    assert msg != nmlogin.LOGIN_REQUIRED
    assert "open nadare" in msg.lower()
    assert "keyring" in msg.lower()


def test_mongil_no_secret_service_no_sealed_remember_on_gives_open_nadare_message(
    tmp_path, monkeypatch, creds
):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: None)
    b = _make_mongil(tmp_path, {"remember_me": True})

    with pytest.raises(BackendError) as ei:
        b.launch()
    msg = str(ei.value)
    assert ei.value.code == 3
    assert msg != nmlogin.LOGIN_REQUIRED
    assert "open nadare" in msg.lower()
    assert "keyring" in msg.lower()


def test_mongil_remember_off_keeps_existing_login_required_message(tmp_path, monkeypatch, creds):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: _LockedKeyring())
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: True)
    b = _make_mongil(tmp_path, {"remember_me": False})

    with pytest.raises(BackendError) as ei:
        b.launch()
    assert ei.value.code == 3
    assert str(ei.value) == nmlogin.LOGIN_REQUIRED


def test_mongil_remember_on_nothing_saved_keeps_existing_login_required_message(
    tmp_path, monkeypatch, creds
):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: _EmptyKeyring())
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: True)
    b = _make_mongil(tmp_path, {"remember_me": True})

    with pytest.raises(BackendError) as ei:
        b.launch()
    assert ei.value.code == 3
    assert str(ei.value) == nmlogin.LOGIN_REQUIRED


def test_mongil_sealed_copy_present_proceeds_even_with_locked_keyring(
    tmp_path, monkeypatch, creds
):
    session = _sample_session()
    assert sealed.seal("netmarble:mongil", nmlogin._encode(session)) is True
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: _LockedKeyring())
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: True)

    seen: dict = {}

    def fake_prefix_command(self, args, extra_env=None, **_kw):
        seen["args"] = list(args)
        return ["umu-run", *args], dict(extra_env or {})

    monkeypatch.setattr(wg.WineGameBackend, "_prefix_command", fake_prefix_command)
    monkeypatch.setattr(wg.WineGameBackend, "_ensure_default_runner", lambda self, strict: None)
    monkeypatch.setattr(wg.WineGameBackend, "_run_vcredist", lambda self, created=False: None)
    patch_everywhere(monkeypatch, wg, "stream", lambda *a, **k: 0)
    b = _make_mongil(tmp_path, {"remember_me": True})
    assert b.launch() == 0
    assert seen["args"][0].endswith("STARDIVE.exe")


def test_czn_locked_keyring_no_sealed_remember_on_gives_open_nadare_message(
    make_backend_context, tmp_path, monkeypatch, creds
):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: _LockedKeyring())
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: True)
    backend = _cred_backend(make_backend_context, tmp_path, remember=True)
    monkeypatch.setattr(backend, "_run_module", _auth_runner([]))

    assert backend.restore() is False
    with pytest.raises(BackendError) as ei:
        backend._raise_login_required()
    msg = str(ei.value)
    assert ei.value.code == 3
    assert "open nadare" in msg.lower()
    assert "keyring" in msg.lower()


def test_czn_no_secret_service_no_sealed_remember_on_gives_open_nadare_message(
    make_backend_context, tmp_path, monkeypatch, creds
):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: None)
    backend = _cred_backend(make_backend_context, tmp_path, remember=True)
    monkeypatch.setattr(backend, "_run_module", _auth_runner([]))

    assert backend.restore() is False
    with pytest.raises(BackendError) as ei:
        backend._raise_login_required()
    msg = str(ei.value)
    assert ei.value.code == 3
    assert "open nadare" in msg.lower()
    assert "keyring" in msg.lower()


def test_czn_remember_off_keeps_existing_message(
    make_backend_context, tmp_path, monkeypatch, creds
):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: _LockedKeyring())
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: True)
    backend = _cred_backend(make_backend_context, tmp_path, remember=False)
    monkeypatch.setattr(backend, "_run_module", _auth_runner([]))

    assert backend.restore() is False
    with pytest.raises(BackendError) as ei:
        backend._raise_login_required()
    assert ei.value.code == 3
    assert str(ei.value) == "log in first, or turn on 'Remember me on this device'"


def test_czn_sealed_copy_present_restores_even_without_keyring(
    make_backend_context, tmp_path, monkeypatch, creds
):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: None)
    czn_backend._reset_process_state()
    backend = _cred_backend(make_backend_context, tmp_path, remember=True)
    assert sealed.seal(
        f"token:{backend.ctx.name}",
        '{"refresh_token": "' + SENTINEL + '", "member_no": "42"}',
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        backend,
        "_run_module",
        _auth_runner(calls, {"refresh_token": "rotated", "member_no": "42"}),
    )

    assert backend.restore() is True
    assert len(calls) == 1


def test_log_start_records_launch_only(caplog):
    """Only ``nadare launch`` writes the start line; other commands stay quiet."""
    import argparse
    import logging

    from nadare import launchnotice

    with caplog.at_level(logging.INFO, logger="nadare.launchnotice"):
        launchnotice.log_start(argparse.Namespace(command="list", profile="x"), "1.0")
        launchnotice.log_start(argparse.Namespace(command="launch", profile=None), "1.0")
    assert [r.getMessage() for r in caplog.records] == ["launch start for (default) (nadare 1.0)"]


def test_unwritable_data_dir_refusal_names_the_cause(monkeypatch, capsys):
    """A shortcut told the data folder cannot be made says so, not just the OS error."""
    from nadare import app, launchnotice
    from nadare.core import paths

    seen = []
    monkeypatch.setattr(paths, "ensure_dirs", lambda: (_ for _ in ()).throw(OSError("read-only")))
    monkeypatch.setattr(
        launchnotice, "refused", lambda cfg, name, msg, code=None, **_k: seen.append(msg)
    )
    assert app.run_cli(["launch", "--profile", "x"]) == 1
    assert seen == ["cannot create data directories: read-only"]
    assert "[error] cannot create data directories: read-only" in capsys.readouterr().err
