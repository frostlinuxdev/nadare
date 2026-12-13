# SPDX-License-Identifier: GPL-3.0-or-later
"""#2282 gap 1: a Steam-shortcut (CLI) launch says when a DirectBackend game needs an update.

Covers:
- CLI launch with a newer published version refuses to start, reports the game and both versions
  via stderr + launchnotice (notification + Gaming Mode dialog), and exits non-zero.
- CLI launch when up to date checks for updates and starts the game.
- CLI launch when the update check raises, times out, or is offline fails open and logs one line.
- CLI launch when only a predownload is available (current version still live) starts the game.
- CLI launch with unknown installed version or optional updates fails open and logs one line.
- GUI launch (``launchgate.play``) with an update available is unchanged.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from _backend_helpers import write_exe

from nadare import app, launchnotice
from nadare.backends import winegame as wg
from nadare.backends.direct import DirectBackend
from nadare.core import directdl, execmount, flatpakgl, holds, launchgate, nvidiarestart
from nadare.core.backends import BackendContext
from nadare.core.config import Config
from nadare.gui import notify


class _StubDirectBackend(DirectBackend):
    """Minimal DirectBackend subclass for offline tests of #2282."""

    kind = "direct-stub"
    game_tag = "stub-game"
    display_name = "Stub Game"
    install_subdir = Path("drive_c/Games/StubGame")
    direct_exe = "StubGame.exe"
    launcher_names = (direct_exe,)
    unofficial_notice = False
    _plan_version = "1.0.0"
    _predownload_version: str | None = None

    @staticmethod
    def plan_factory(_fetch=None, **_kwargs) -> directdl.Plan:
        return directdl.Plan(
            game_tag="stub-game",
            version=_StubDirectBackend._plan_version,
            files=(),
        )

    @staticmethod
    def predownload_factory(_fetch=None, **_kwargs) -> directdl.Plan | None:
        if _StubDirectBackend._predownload_version is None:
            return None
        return directdl.Plan(
            game_tag="stub-game",
            version=_StubDirectBackend._predownload_version,
            files=(),
        )


@pytest.fixture(autouse=True)
def _hermetic_launch_env(monkeypatch):
    """Keep tests offline and bypass host-dependent launchgate guards."""
    monkeypatch.setattr(flatpakgl, "guard_launch", lambda _b: None)
    monkeypatch.setattr(nvidiarestart, "guard_launch", lambda _b: None)
    monkeypatch.setattr(execmount, "guard_launch", lambda _b: None)
    monkeypatch.setattr(holds, "blocking_hold", lambda *_a, **_k: None)
    monkeypatch.setattr(wg.vcredist, "ensure", lambda *_a, **_k: None)
    monkeypatch.setattr(_StubDirectBackend, "_plan_version", "1.0.0")
    monkeypatch.setattr(_StubDirectBackend, "_predownload_version", None)


def _setup_direct_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    installed: str | None = "1.0.0",
    published: str = "1.0.0",
    predownload: str | None = None,
    title: str = "Stub Game",
    backend_cls: type[_StubDirectBackend] = _StubDirectBackend,
) -> tuple[Path, _StubDirectBackend, list[str]]:
    """Create a config + installed stub DirectBackend and capture launches."""
    config_path = tmp_path / "config.json"
    cfg = Config.load(config_path)
    cfg.add_profile("stub", backend="wine", title=title)
    cfg.save()

    ctx = BackendContext(name="stub", profile=cfg.profile("stub"), config=cfg)
    backend = backend_cls(ctx)
    write_exe(backend.direct_target(), "MZ")
    if installed is not None:
        backend._write_version_file(installed, backend.game_tag)

    monkeypatch.setattr(_StubDirectBackend, "_plan_version", published)
    monkeypatch.setattr(_StubDirectBackend, "_predownload_version", predownload)

    started: list[str] = []
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda **_k: None)
    monkeypatch.setattr(backend, "_ensure_sign_in_runtime", lambda: None)
    monkeypatch.setattr(backend, "_ensure_game_drive", lambda: None)
    monkeypatch.setattr(backend, "_launch_direct", lambda: started.append("launched") or 0)
    monkeypatch.setattr(app, "create_backend", lambda *_a, **_k: backend)
    return config_path, backend, started


def test_cli_launch_update_available_refuses_and_notifies_in_game_mode(
    tmp_path, monkeypatch, capsys, caplog
):
    config_path, _backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.0.0", published="1.2.0", title="Wuthering Waves"
    )
    notes: list[tuple[str, str]] = []
    dialogs: list[tuple[str, str]] = []
    monkeypatch.setattr(launchnotice, "has_terminal", lambda: False)
    monkeypatch.setattr(launchnotice, "in_game_mode", lambda: True)
    monkeypatch.setattr(notify, "send", lambda s, b="": notes.append((s, b)) or True)
    monkeypatch.setattr(
        launchnotice, "show_dialog", lambda t, b, **_k: dialogs.append((t, b)) or True
    )

    with caplog.at_level(logging.WARNING, logger="nadare"):
        code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    expected = (
        "Update needed: open Nadare to update Wuthering Waves (installed 1.0.0, latest 1.2.0)"
    )
    assert code != 0
    assert started == [], "game process must not be started when an update is available"
    assert expected in capsys.readouterr().err
    assert expected in caplog.text
    assert len(notes) == 1 and expected in notes[0][1]
    assert len(dialogs) == 1 and expected in dialogs[0][1]


def test_cli_launch_up_to_date_checks_and_starts(tmp_path, monkeypatch):
    config_path, backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.2.0", published="1.2.0"
    )
    checked: list[str] = []
    real_check = backend.check_update

    def spy_check() -> None:
        checked.append("checked")
        real_check()

    monkeypatch.setattr(backend, "check_update", spy_check)

    code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    assert code == 0
    assert checked == ["checked"]
    assert started == ["launched"]


def test_cli_launch_check_raises_fails_open_with_one_log_line(tmp_path, monkeypatch, caplog):
    config_path, backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.0.0", published="1.2.0"
    )

    def boom() -> None:
        raise RuntimeError("feed unreachable")

    monkeypatch.setattr(backend, "check_update", boom)

    with caplog.at_level(logging.INFO, logger="nadare.launchnotice"):
        code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    assert code == 0
    assert started == ["launched"]
    lines = [r.getMessage() for r in caplog.records if "update check" in r.getMessage().lower()]
    assert len(lines) == 1
    assert "feed unreachable" in lines[0]


def test_cli_launch_check_times_out_fails_open_with_one_log_line(tmp_path, monkeypatch, caplog):
    config_path, backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.0.0", published="1.2.0"
    )
    release = threading.Event()

    def slow_check() -> None:
        release.wait(timeout=5.0)

    monkeypatch.setattr(backend, "check_update", slow_check)
    monkeypatch.setattr(launchnotice, "CLI_UPDATE_CHECK_TIMEOUT", 0.05)

    try:
        with caplog.at_level(logging.INFO, logger="nadare.launchnotice"):
            code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])
    finally:
        release.set()

    assert code == 0
    assert started == ["launched"]
    lines = [r.getMessage() for r in caplog.records if "update check" in r.getMessage().lower()]
    assert len(lines) == 1
    assert "timed out" in lines[0].lower()


def test_cli_launch_offline_feed_error_fails_open_with_one_log_line(tmp_path, monkeypatch, caplog):
    config_path, backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.0.0", published="1.2.0"
    )

    def offline_manifest() -> Any:
        raise OSError("network unreachable")

    monkeypatch.setattr(backend, "_load_manifest", offline_manifest)

    with caplog.at_level(logging.INFO, logger="nadare.launchnotice"):
        code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    assert code == 0
    assert started == ["launched"]
    lines = [r.getMessage() for r in caplog.records if "update check" in r.getMessage().lower()]
    assert len(lines) == 1


def test_cli_launch_predownload_only_starts(tmp_path, monkeypatch):
    config_path, backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.0.0", published="1.0.0", predownload="2.0.0"
    )
    checked: list[str] = []
    real_check = backend.check_update

    def spy_check() -> None:
        checked.append("checked")
        real_check()

    monkeypatch.setattr(backend, "check_update", spy_check)

    code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    assert code == 0
    assert checked == ["checked"]
    assert started == ["launched"]
    status = backend.status()
    assert status.data.get("predownload_version") == "2.0.0"
    assert status.data.get("update_available") is False


def test_cli_launch_unknown_installed_version_fails_open_with_one_log_line(
    tmp_path, monkeypatch, caplog
):
    config_path, _backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed=None, published="1.2.0"
    )

    with caplog.at_level(logging.INFO, logger="nadare.launchnotice"):
        code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    assert code == 0
    assert started == ["launched"]
    lines = [r.getMessage() for r in caplog.records if "update check" in r.getMessage().lower()]
    assert len(lines) == 1


def test_cli_launch_optional_updates_fails_open_with_one_log_line(tmp_path, monkeypatch, caplog):
    class _OptionalDirectBackend(_StubDirectBackend):
        updates_optional = True

    config_path, _backend, started = _setup_direct_profile(
        tmp_path,
        monkeypatch,
        installed="1.0.0",
        published="1.2.0",
        backend_cls=_OptionalDirectBackend,
    )

    with caplog.at_level(logging.INFO, logger="nadare.launchnotice"):
        code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    assert code == 0
    assert started == ["launched"]
    lines = [r.getMessage() for r in caplog.records if "update check" in r.getMessage().lower()]
    assert len(lines) == 1


def test_page_timeout_keeps_cache_and_allows_launch(tmp_path, monkeypatch):
    import json
    import time

    _, backend, started = _setup_direct_profile(tmp_path, monkeypatch)
    backend._write_latest("1.0.0")
    cache = backend._latest_path()
    old = json.loads(cache.read_text())
    old["checked_at"] = time.time() - 901
    cache.write_text(json.dumps(old))
    attempts = []

    def offline():
        attempts.append(1)
        raise TimeoutError

    monkeypatch.setattr(backend, "_load_manifest", offline)
    backend.ctx.game_page = True
    backend.check_update()
    assert attempts == [1]
    assert backend._read_latest() == old
    assert launchgate.play(backend) == 0
    assert started == ["launched"]


def test_gui_launch_with_update_available_is_unchanged(tmp_path, monkeypatch):
    _config_path, backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.0.0", published="1.2.0"
    )
    backend.check_update()
    assert backend.status().data["update_available"] is True

    # GUI launches go through launchgate.play(backend) directly, never app._launch_backend.
    code = launchgate.play(backend)

    assert code == 0
    assert started == ["launched"]


def test_cli_launch_unexpected_error_in_the_check_fails_open(tmp_path, monkeypatch, caplog):
    # Any error while deciding (not only in check_update) must launch the game as before:
    # only a confirmed newer version stops a shortcut launch (#2282).
    config_path, backend, started = _setup_direct_profile(
        tmp_path, monkeypatch, installed="1.0.0", published="1.2.0"
    )
    real = backend._read_version_file
    calls = []

    def first_call_breaks():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("version file unreadable")
        return real()

    monkeypatch.setattr(backend, "_read_version_file", first_call_breaks)

    with caplog.at_level(logging.INFO, logger="nadare.launchnotice"):
        code = app.run_cli(["-c", str(config_path), "launch", "-p", "stub"])

    assert code == 0
    assert started == ["launched"]
    lines = [r.getMessage() for r in caplog.records if "update check" in r.getMessage().lower()]
    assert len(lines) == 1
    assert "version file unreadable" in lines[0]
