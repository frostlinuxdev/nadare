# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace starts directly, and falls back to the publisher's launcher (#1979).

The launcher's launch handoff is recreated from constants read out of the launcher the
prefix already holds. These tests use a *synthetic* image with invented strings: no real
constant appears here, and nothing needs Wine, Proton or the network.
"""

from __future__ import annotations

import base64
import json
import subprocess
import time
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import direct_silverpalace as direct_sp
from nadare.core import backends, stopstate
from nadare.core import silverpalace_direct as spd
from nadare.core import silverpalace_launcher as spl
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"
APP = "SilverPalaceLauncherGlobal.exe"
#: Invented strings for the synthetic image; they are not the publisher's.
KEY = b"unit-test-key-0123456789"
IV = b"unit-test-iv-012"
ENV = "unit_test_release"


def _image(key: bytes = KEY, iv: bytes = IV, env: str = ENV, copies: int = 1) -> bytes:
    """IV, a small gap, the key, its base64, then the env before the updater anchor."""
    blob = bytearray(b"header\x00")
    for _ in range(copies):
        blob += iv + b"\x00\x00\x00\x00" + key + b"\x00"
        blob += base64.b64encode(key) + b"\x00"
        blob += env.encode() + b"\x00"
        blob += b"SilverPalaceLauncherGlobal_OFFICIAL_UpdateServer\x00"
        blob += b"trailer\x00"
    return bytes(blob)


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)
    monkeypatch.delenv("NADARE_SILVERPALACE", raising=False)


@pytest.fixture
def prefix(tmp_path):
    root = tmp_path / "prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return root


def _fake_launcher(prefix: Path, image: bytes = _image()) -> Path:
    folder = prefix / spl.LAUNCHER_DIR
    (folder / "1.2.8.2345").mkdir(parents=True, exist_ok=True)
    (folder / spl.LAUNCHER_EXE).write_bytes(b"stub")
    app = folder / "1.2.8.2345" / APP
    app.write_bytes(image)
    return app


@pytest.fixture
def backend(tmp_path, prefix, monkeypatch):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    (b.install_dir() / sp.GAME_EXE).write_bytes(b"exe")
    monkeypatch.setattr(type(b), "_launcher_running", lambda self: False)
    monkeypatch.setattr(spl, "ensure_launcher", lambda *a, **k: spl.launcher_path(prefix))
    return b


def _lines(backend, monkeypatch) -> list[str]:
    lines: list[str] = []
    monkeypatch.setattr(backend, "info", lambda message, **_data: lines.append(message))
    return lines


# ---------------------------------------------------------------- the extractor itself
def test_the_extractor_finds_the_only_pair_in_a_synthetic_image():
    found = spd.extract_constants(_image())
    assert (found.key, found.iv, found.env) == (KEY, IV, ENV)


def test_the_extractor_refuses_an_image_without_a_pair():
    with pytest.raises(spd.HandoffError):
        spd.extract_constants(b"nothing useful here\x00" * 8)


def test_the_extractor_refuses_two_pairs_instead_of_guessing():
    with pytest.raises(spd.HandoffError):
        spd.extract_constants(_image(copies=2))


def test_the_extractor_refuses_an_iv_that_is_not_adjacent():
    blob = IV + b"\x00" * 40 + KEY + b"\x00" + base64.b64encode(KEY) + b"\x00"
    with pytest.raises(spd.HandoffError):
        spd.extract_constants(blob)


# ---------------------------------------------------------------- the handoff it builds
def test_seal_and_unseal_round_trip():
    text = b"a small ticket"
    sealed = spd.seal(text, KEY, IV)
    assert spd.unseal(sealed, KEY, IV) == text


def test_the_handoff_names_the_mapping_and_seals_the_ticket_in_it():
    name, key_arg, sealed = spd.build_handoff(
        constants=spd.Constants(KEY, IV, ENV),
        install_dir=r"C:\Games\Silver Palace",
        device="0" * 36,
        mac="AA:BB:CC:DD:EE:FF",
    )
    assert spd.unseal(key_arg, KEY, IV) == name.encode()
    assert name.startswith("SilverPalace_") and len(name) == len("SilverPalace_") + 32
    assert len(sealed) < spd.MAPPING_SIZE
    ticket = json.loads(spd.unseal(sealed, KEY, IV))
    assert set(ticket) == {
        "DeviceUDID",
        "InstallDir",
        "IpcPipeName",
        "SubPlatform",
        "Ticket",
        "Timestamp",
        "TrackId",
        "account",
        "env",
    }
    assert ticket["env"] == ENV
    assert ticket["InstallDir"] == r"C:\Games\Silver Palace"
    assert ticket["IpcPipeName"].startswith("\\\\.\\pipe\\SPLauncher_")
    assert ticket["Ticket"].startswith("||AA:BB:CC:DD:EE:FF|")
    assert ticket["Ticket"].endswith("|" + base64.b64encode(KEY).decode())
    assert ticket["SubPlatform"] == ticket["TrackId"] == ticket["account"] == ""


def test_the_prebuilt_helper_and_its_source_are_pinned():
    assert spd._sha256(spd.SHIM_PREBUILT) == spd.SHIM_PREBUILT_SHA256
    assert spd._sha256(spd.SHIM_SOURCE) == spd.SHIM_SOURCE_SHA256


def test_an_image_without_the_environment_string_is_refused():
    blob = IV + b"\x00" * 4 + KEY + b"\x00" + base64.b64encode(KEY) + b"\x00"
    with pytest.raises(spd.HandoffError):
        spd.extract_constants(blob)


def test_the_device_id_and_mac_are_kept_per_profile(tmp_path, prefix):
    data = tmp_path / "data"
    first = spd.device_id(data, prefix)
    assert len(first) == 36 and spd.device_id(data, prefix) == first
    mac = spd.adapter_address(data)
    if mac:  # a host without a physical adapter has none
        assert spd.adapter_address(data) == mac


def test_the_launcher_registry_device_id_wins(prefix, tmp_path):
    (prefix / "system.reg").write_text(
        '"DeviceUDID"="ABCDEF0123456789ABCDEF0123456789ABCD"', "utf-8"
    )
    assert spd.device_id(tmp_path / "data", prefix) == "abcdef0123456789abcdef0123456789abcd"


def test_the_helper_command_starts_the_top_level_game_inside_the_prefix(prefix, tmp_path):
    install = prefix / "drive_c" / "Games" / "Silver Palace"
    argv = spd.shim_argv(
        prefix=prefix,
        install_dir=install,
        shim=prefix / "drive_c" / "Games" / ".nadare" / "sp-shim" / "sp_handoff.exe",
        name="SilverPalace_" + "0" * 32,
        key_arg="k",
        sealed="s",
        extra=["-dx12"],
    )
    assert argv[4] == r"C:\Games\Silver Palace\SilverPalaceClient.exe"
    assert argv[5] == r"C:\Games\Silver Palace"
    assert argv[-1] == "-dx12"


def _picker_backend(tmp_path, prefix, monkeypatch, **profile):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game"), **profile}
    backend = backends.get(KIND)(make_context(tmp_path, KIND, values))
    backend.install_dir().mkdir(parents=True, exist_ok=True)
    (backend.install_dir() / sp.GAME_EXE).write_bytes(b"exe")
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    monkeypatch.setattr(spl, "ensure_launcher", lambda *a, **k: spl.launcher_path(prefix))
    return backend


def test_the_api_picker_is_offered_with_both_directx_versions():
    from nadare.core import graphicsapi

    assert {"dx11", "dx12"} == {value for _label, value in graphicsapi.choices(KIND)}


def test_saved_auto_adds_no_switch_to_the_helper(tmp_path, prefix, monkeypatch):
    from nadare.core import graphicsapi

    assert graphicsapi.describe_launch(KIND, "auto") == ("dx12", "dx12")
    backend = _picker_backend(tmp_path, prefix, monkeypatch, graphics_api="auto")
    _fake_launcher(prefix)
    backend._direct_mode = "direct"
    argv = backend._direct_argv(backend.direct_target())
    assert "-dx11" not in argv and "-dx12" not in argv


def test_the_api_picker_adds_its_switch_after_the_helper_arguments(tmp_path, prefix, monkeypatch):
    backend = _picker_backend(tmp_path, prefix, monkeypatch, graphics_api="dx11")
    _fake_launcher(prefix)
    backend._direct_mode = "direct"
    argv = backend._direct_argv(backend.direct_target())
    assert argv[-1] == "-dx11"
    assert argv[1].startswith("SilverPalace_") and argv[2] and argv[3]  # positional arguments
    assert "-dx12" not in argv


def test_launch_arguments_win_over_the_picker(tmp_path, prefix, monkeypatch):
    backend = _picker_backend(
        tmp_path, prefix, monkeypatch, graphics_api="dx11", launch_args=["-dx12"]
    )
    _fake_launcher(prefix)
    backend._direct_mode = "direct"
    argv = backend._direct_argv(backend.direct_target())
    assert "-dx11" not in argv and argv.count("-dx12") == 1


def test_the_launcher_route_gets_no_game_switch(tmp_path, prefix, monkeypatch):
    backend = _picker_backend(tmp_path, prefix, monkeypatch, graphics_api="dx11")
    _fake_launcher(prefix)
    argv = backend._direct_argv(backend.direct_target())
    assert argv == [str(spl.launcher_path(prefix)), spl.SHORTCUT_ARG]


# ---------------------------------------------------------------- the backend wiring
def test_direct_mode_builds_the_helper_command(backend, prefix, monkeypatch):
    app = _fake_launcher(prefix)
    assert app.is_file()
    backend._direct_mode = "direct"
    argv = backend._direct_argv(backend.direct_target())
    assert Path(argv[0]).name == spd.SHIM_NAME and Path(argv[0]).is_file()
    assert argv[1].startswith("SilverPalace_")
    assert spd.unseal(argv[2], KEY, IV) == argv[1].encode()
    assert argv[4].endswith(r"\SilverPalaceClient.exe")
    assert "-dx11" not in argv and "-dx12" not in argv  # No saved choice


def test_launcher_mode_is_unchanged(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    argv = backend._direct_argv(backend.direct_target())
    assert argv == [str(spl.launcher_path(prefix)), spl.SHORTCUT_ARG]


def test_a_missing_pair_falls_back_to_the_launcher(backend, prefix, monkeypatch):
    _fake_launcher(prefix, image=b"no constants in here")
    monkeypatch.setattr(spl, "ensure_launcher", lambda *a, **k: spl.launcher_path(prefix))
    lines = _lines(backend, monkeypatch)
    backend._direct_mode = "direct"
    argv = backend._direct_argv(backend.direct_target())
    assert argv == [str(spl.launcher_path(prefix)), spl.SHORTCUT_ARG]
    assert backend._direct_mode == "launcher"
    assert any("direct start is unavailable" in line for line in lines)


def _attempts(backend, monkeypatch, *, pids, runs=0.0, saved=True, stopped=False):
    """Fake Play attempts. ``pids`` is what the watcher sees while the first one runs;
    ``saved`` writes the launch's stop request as a real launch does, and ``stopped``
    removes it again the way Stop does."""
    calls: list[str] = []

    def attempt() -> int:
        calls.append(backend._direct_mode)
        if len(calls) == 1:
            if saved:
                stopstate.save(backend.prefix(), kind="none")
            time.sleep(runs)
            if stopped:
                stopstate.clear(backend.prefix())
        return 1 if len(calls) == 1 else 0

    seen = iter(pids)
    monkeypatch.setattr(backend, "_run_direct_launch", attempt)
    monkeypatch.setattr(backend, "_game_pids", lambda: next(seen, []))
    monkeypatch.setattr(direct_sp, "DIRECT_POLL_SECONDS", 0.05)
    return calls


def test_a_game_that_never_appears_opens_the_launcher(backend, monkeypatch):
    calls = _attempts(backend, monkeypatch, pids=[], runs=0.3)
    lines = _lines(backend, monkeypatch)
    assert backend._launch_direct() == 0
    assert calls == ["direct", "launcher"]
    assert sum("did not reach the game" in line for line in lines) == 1


def test_a_slow_setup_still_opens_the_launcher(backend, monkeypatch):
    # The first Play creates the prefix and fetches the launcher: the time before the game
    # starts does not count, only whether it came up and how long it stayed.
    monkeypatch.setattr(direct_sp, "DIRECT_EARLY_EXIT_SECONDS", 0.5)
    calls = _attempts(backend, monkeypatch, pids=[], runs=0.8)
    _lines(backend, monkeypatch)
    backend._launch_direct()
    assert calls == ["direct", "launcher"]


def test_a_game_that_quits_soon_after_starting_opens_the_launcher(backend, monkeypatch):
    # A refused handoff: the game process appears, then quits about 10 s later (measured).
    monkeypatch.setattr(direct_sp, "DIRECT_EARLY_EXIT_SECONDS", 5.0)
    calls = _attempts(backend, monkeypatch, pids=[[1]] * 4, runs=0.5)
    lines = _lines(backend, monkeypatch)
    assert backend._launch_direct() == 0
    assert calls == ["direct", "launcher"]
    assert sum("closed right after starting" in line for line in lines) == 1


def test_a_game_that_ran_is_not_relaunched(backend, monkeypatch):
    monkeypatch.setattr(direct_sp, "DIRECT_EARLY_EXIT_SECONDS", 0.2)
    calls = _attempts(backend, monkeypatch, pids=[[1]] * 100, runs=0.6)
    _lines(backend, monkeypatch)
    assert backend._launch_direct() == 1
    assert calls == ["direct"]


def test_stop_soon_after_starting_does_not_open_the_launcher(backend, monkeypatch):
    monkeypatch.setattr(direct_sp, "DIRECT_EARLY_EXIT_SECONDS", 5.0)
    calls = _attempts(backend, monkeypatch, pids=[[1]] * 4, runs=0.5, stopped=True)
    _lines(backend, monkeypatch)
    backend._launch_direct()
    assert calls == ["direct"]


def test_stop_before_the_game_appears_does_not_open_the_launcher(backend, monkeypatch):
    calls = _attempts(backend, monkeypatch, pids=[], runs=0.3, stopped=True)
    _lines(backend, monkeypatch)
    backend._launch_direct()
    assert calls == ["direct"]


def test_a_cancelled_play_does_not_open_the_launcher(backend, monkeypatch):
    calls = _attempts(backend, monkeypatch, pids=[], runs=0.1)
    monkeypatch.setattr(type(backend.ctx.cancel), "cancelled", property(lambda self: True))
    _lines(backend, monkeypatch)
    backend._launch_direct()
    assert calls == ["direct"]


def _refused_run(backend, monkeypatch):
    monkeypatch.setattr(direct_sp, "DIRECT_EARLY_EXIT_SECONDS", 5.0)
    return _attempts(backend, monkeypatch, pids=[[1]] * 4, runs=0.5)


def test_the_switch_is_on_by_default_and_shown_in_settings(backend):
    option = next(o for o in backend.options if o.key == direct_sp.DIRECT_OPTION)
    assert option.kind == "bool" and option.default is True
    assert "most players" in option.help.lower() and "leave this on" in option.help
    assert "Turn it off" in option.help and "publisher's launcher" in option.help
    assert backend._direct_start_enabled()


def test_a_refused_start_turns_the_switch_off(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    calls = _refused_run(backend, monkeypatch)
    _lines(backend, monkeypatch)
    backend._launch_direct()
    assert calls == ["direct", "launcher"]
    assert backend.ctx.profile[direct_sp.DIRECT_OPTION] is False
    calls.clear()
    backend._launch_direct()
    assert calls == ["launcher"]  # straight to the launcher, no second wait


def test_turning_the_switch_back_on_tries_the_direct_start(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    calls = _refused_run(backend, monkeypatch)
    _lines(backend, monkeypatch)
    backend._launch_direct()
    backend.ctx.set(direct_sp.DIRECT_OPTION, True)
    calls.clear()
    monkeypatch.setattr(backend, "_game_pids", lambda: [])
    backend._launch_direct()
    assert calls[0] == "direct"


def test_a_game_that_never_appeared_keeps_the_switch_on(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    calls = _attempts(backend, monkeypatch, pids=[], runs=0.2)
    _lines(backend, monkeypatch)
    backend._launch_direct()
    assert calls == ["direct", "launcher"]
    assert backend._direct_start_enabled()


def test_a_stop_keeps_the_switch_on(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    monkeypatch.setattr(direct_sp, "DIRECT_EARLY_EXIT_SECONDS", 5.0)
    _attempts(backend, monkeypatch, pids=[[1]] * 4, runs=0.5, stopped=True)
    _lines(backend, monkeypatch)
    backend._launch_direct()
    assert backend._direct_start_enabled()


def _notices(backend, monkeypatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(
        backend.ctx, "emit", lambda event: sent.append((event.data or {}).get("notify", ""))
    )
    return sent


def test_a_refused_start_tells_the_player_once(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    _refused_run(backend, monkeypatch)
    sent = _notices(backend, monkeypatch)
    backend._launch_direct()
    told = [n for n in sent if n]
    assert len(told) == 1 and "Start Game" in told[0] and "turned off" in told[0]
    sent.clear()
    backend._launch_direct()  # switched off: straight to the launcher, no second notice
    assert not [n for n in sent if n]


def test_a_game_that_never_appeared_tells_the_player(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    _attempts(backend, monkeypatch, pids=[], runs=0.2)
    sent = _notices(backend, monkeypatch)
    backend._launch_direct()
    assert len([n for n in sent if n]) == 1


def test_a_good_start_and_a_stop_tell_nothing(backend, prefix, monkeypatch):
    _fake_launcher(prefix)
    monkeypatch.setattr(direct_sp, "DIRECT_EARLY_EXIT_SECONDS", 5.0)
    _attempts(backend, monkeypatch, pids=[[1]] * 4, runs=0.5, stopped=True)
    sent = _notices(backend, monkeypatch)
    backend._launch_direct()
    assert not [n for n in sent if n]


def test_the_helper_is_built_without_a_console_window(tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def run(argv, **_kw):
        seen.append(argv)
        Path(argv[argv.index("-o") + 1]).write_bytes(b"MZ")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(
        spd.shutil, "which", lambda name, *_a, **_k: "/usr/bin/x86_64-w64-mingw32-gcc"
    )
    monkeypatch.setattr(spd.subprocess, "run", run)
    assert spd._build_shim(tmp_path) is not None
    assert "-mwindows" in seen[0]
    script = (Path(__file__).resolve().parents[1] / "scripts" / "build_sp_shim.sh").read_text()
    assert "-mwindows" in script


def test_the_newest_launcher_folder_wins_by_number(prefix):
    old = _fake_launcher(prefix)
    newer = prefix / spl.LAUNCHER_DIR / "1.2.10.100" / APP
    newer.parent.mkdir(parents=True)
    newer.write_bytes(b"newer")
    assert old.parent.name > newer.parent.name  # as text, 1.2.8 sorts after 1.2.10
    assert spd.find_launcher_app(prefix) == newer


def test_the_switch_off_keeps_the_launcher_only(backend, monkeypatch):
    backend.ctx.set(direct_sp.DIRECT_OPTION, False)
    calls: list[str] = []

    def attempt() -> int:
        calls.append(backend._direct_mode)
        return 0

    monkeypatch.setattr(backend, "_run_direct_launch", attempt)
    lines = _lines(backend, monkeypatch)
    assert backend._launch_direct() == 0
    assert calls == ["launcher"]
    assert any("Start without the launcher is off" in line for line in lines)
