# SPDX-License-Identifier: GPL-3.0-or-later
"""A game prefix launched by both the Flatpak and a host build is reported (#2287).

The Kuro SDK (Wuthering Waves, Punishing: Gray Raven) drops its saved sign-in when the same
prefix is started from the Flatpak and then from the AppImage or a native build. Each launch
records which kind of install started the prefix; a launch from the other kind says so.
"""

from __future__ import annotations

import contextlib
import json
import threading

from _backend_helpers import make_context

from nadare.backends.direct_bpsr import BpsrBackend
from nadare.backends.winegame_parts import launching
from nadare.core import prefixowner
from nadare.core.events import Event


def test_the_install_kind_is_flatpak_inside_the_flatpak(monkeypatch):
    monkeypatch.setattr(prefixowner.sandbox, "in_flatpak", lambda: True)
    assert prefixowner.install_kind() == "flatpak"
    monkeypatch.setattr(prefixowner.sandbox, "in_flatpak", lambda: False)
    assert prefixowner.install_kind() == "host"


def test_a_first_launch_records_the_owner_and_says_nothing(tmp_path):
    assert prefixowner.check_and_record(tmp_path, kind="host", version="0.1.0b34") is None
    record = json.loads((tmp_path / prefixowner.RECORD_NAME).read_text())
    assert record["kind"] == "host"
    assert record["version"] == "0.1.0b34"


def test_the_same_kind_again_says_nothing(tmp_path):
    prefixowner.check_and_record(tmp_path, kind="flatpak", version="0.1.0b31")
    assert prefixowner.check_and_record(tmp_path, kind="flatpak", version="0.1.0b34") is None


def test_the_other_kind_is_reported_with_its_version_and_takes_over(tmp_path):
    prefixowner.check_and_record(tmp_path, kind="flatpak", version="0.1.0b31")
    message = prefixowner.check_and_record(tmp_path, kind="host", version="0.1.0b34")
    assert message is not None
    assert "Nadare Flatpak (0.1.0b31)" in message
    assert "sign" in message
    record = json.loads((tmp_path / prefixowner.RECORD_NAME).read_text())
    assert record["kind"] == "host"
    # Only the switch is reported, not every launch after it.
    assert prefixowner.check_and_record(tmp_path, kind="host", version="0.1.0b34") is None


def test_a_host_owner_is_named_as_the_appimage_or_native_build(tmp_path):
    prefixowner.check_and_record(tmp_path, kind="host", version="0.1.0b33")
    message = prefixowner.check_and_record(tmp_path, kind="flatpak", version="0.1.0b34")
    assert "AppImage or native Nadare (0.1.0b33)" in message


def test_an_unreadable_record_is_replaced_without_a_warning(tmp_path):
    (tmp_path / prefixowner.RECORD_NAME).write_text("{not json")
    assert prefixowner.check_and_record(tmp_path, kind="host", version="0.1.0b34") is None
    assert json.loads((tmp_path / prefixowner.RECORD_NAME).read_text())["kind"] == "host"


def test_a_missing_or_unwritable_prefix_is_ignored(tmp_path):
    assert prefixowner.check_and_record(tmp_path / "missing", kind="host", version="x") is None
    assert not (tmp_path / "missing").exists()
    target = tmp_path / prefixowner.RECORD_NAME
    target.mkdir()  # cannot be replaced by a file
    assert prefixowner.check_and_record(tmp_path, kind="host", version="x") is None


def test_a_symlinked_record_is_not_followed(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"kind": "flatpak", "version": "1"}))
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    (prefix / prefixowner.RECORD_NAME).symlink_to(outside)
    assert prefixowner.check_and_record(prefix, kind="host", version="x") is None
    assert json.loads(outside.read_text())["kind"] == "flatpak"


class _Probe:
    result = ""

    def start(self):
        return self

    def stop(self) -> None:
        pass

    def join(self, timeout=None) -> None:
        pass


def _launch(tmp_path, monkeypatch, kind):
    game_dir = tmp_path / "game"
    game_dir.mkdir(exist_ok=True)
    target = game_dir / "Game.exe"
    target.write_bytes(b"MZ")
    prefix = tmp_path / "prefix"
    prefix.mkdir(exist_ok=True)
    ctx = make_context(
        tmp_path, "direct-bpsr", {"prefix": str(prefix), "install_dir": str(game_dir)}
    )
    events: list[Event] = []
    ctx.emit = events.append
    backend = BpsrBackend(ctx)
    monkeypatch.setattr(prefixowner, "install_kind", lambda: kind)
    monkeypatch.setattr(backend, "direct_target", lambda: target)
    monkeypatch.setattr(backend, "_run_vcredist", lambda *args, **kwargs: None)
    monkeypatch.setattr(backend, "_direct_argv", lambda target: [str(target)])
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args, env=None, **kwargs: (["proton-run", *args], {})
    )
    monkeypatch.setattr(backend, "_secure_wrap", lambda argv, env: (argv, env))
    monkeypatch.setattr(backend, "_record_polite_stop", lambda *args, **kwargs: None)
    monkeypatch.setattr(backend, "_runtime_note", lambda: "")
    monkeypatch.setattr(backend, "_runner_facts", lambda: {})
    monkeypatch.setattr(backend, "_log_launch_details", lambda env: None)
    monkeypatch.setattr(backend, "_run_lock", contextlib.nullcontext)
    closed = threading.Event()
    closed.set()
    monkeypatch.setattr(backend, "_game_process_watch", lambda: contextlib.nullcontext(closed))
    monkeypatch.setattr(backend, "_begin_game_output", lambda: None)
    monkeypatch.setattr(backend, "_end_game_output", lambda: None)
    monkeypatch.setattr(backend, "_stop_link_relay", lambda: None)
    monkeypatch.setattr(type(backend), "_renderer_probe", lambda self: _Probe())
    monkeypatch.setattr(launching.graphics, "effective_renderer", lambda profile: (None, ""))
    monkeypatch.setattr(launching, "stream", lambda *args, **kwargs: 0)
    assert backend._launch_direct() == 0
    return events, prefix


def test_a_game_launch_reports_a_prefix_last_started_by_the_other_install(
    tmp_path, monkeypatch
):
    events, prefix = _launch(tmp_path, monkeypatch, "flatpak")
    assert (prefix / prefixowner.RECORD_NAME).is_file()
    assert not [e for e in events if "Nadare Flatpak" in e.message]

    events, _prefix = _launch(tmp_path, monkeypatch, "host")
    status = [e.message for e in events if e.kind == "status" and "Nadare Flatpak" in e.message]
    logged = [e.message for e in events if e.kind == "log" and "Nadare Flatpak" in e.message]
    assert status and logged
