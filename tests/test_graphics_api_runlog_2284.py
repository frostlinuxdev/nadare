# SPDX-License-Identifier: GPL-3.0-or-later
"""#2284 step 1: record the chosen Graphics API in the run log header.

The run log header records the profile's chosen Graphics API key and the switch it adds (or the
switch the player's own Launch arguments force) across every launch path: direct exe, publisher
launcher, Proton/umu and plain Wine. Defaults name the recommendation. Games without a Graphics
API choice show nothing new.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe
from _parts_patch import patch_everywhere

from nadare.backends import winegame
from nadare.backends.wine import WineBackend
from nadare.backends.winegame import WineGameBackend
from nadare.core import graphics, graphicsapi, protoncmd
from nadare.core.backends import get


class _DummyProbe:
    result = None

    def start(self):
        return self

    def stop(self):
        return None

    def join(self, timeout=None):
        return None


def _setup_launch(tmp_path: Path, monkeypatch, backend: WineGameBackend, *, runner_kind: str):
    """Stub external runner/process calls so launch() emits its real header lines offline."""
    install = tmp_path / "game"
    install.mkdir(parents=True, exist_ok=True)
    exe = install / (getattr(backend, "direct_exe", None) or "Game.exe")
    exe.write_bytes(b"MZ")
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True, exist_ok=True)

    if runner_kind == "proton":
        proton = tmp_path / "proton-runner"
        proton.mkdir(exist_ok=True)
        write_exe(proton / "proton")
        umu = write_exe(tmp_path / "umu-run")
        backend.ctx.profile["umu_binary"] = str(umu)
        monkeypatch.setattr(backend, "resolve_runner", lambda: (str(proton), "proton"))
        monkeypatch.setattr(
            protoncmd,
            "proton_argv",
            lambda args, **_kw: [str(umu), *args],
        )
    else:
        wine = write_exe(tmp_path / "wine")
        backend.ctx.profile["wine_binary"] = str(wine)
        monkeypatch.setattr(backend, "resolve_runner", lambda: (None, "wine"))

    monkeypatch.setattr(backend, "_ensure_default_runner", lambda **_kw: None)
    monkeypatch.setattr(backend, "_run_vcredist", lambda **_kw: None)
    monkeypatch.setattr(backend, "_secure_wrap", lambda argv, env: (argv, env))
    monkeypatch.setattr(backend, "_record_polite_stop", lambda *_a, **_kw: None)
    monkeypatch.setattr(backend, "_log_launch_details", lambda _env: None)
    monkeypatch.setattr(backend, "_renderer_probe", lambda: _DummyProbe())
    monkeypatch.setattr(backend, "_run_lock", lambda: nullcontext())
    monkeypatch.setattr(
        backend, "_game_process_watch", lambda *_a, **_kw: nullcontext(_DummyEvent())
    )
    monkeypatch.setattr(graphics, "dxvk_ok", lambda: True)
    monkeypatch.setattr(graphics, "vulkan_info", lambda **_k: graphics.VulkanInfo(True, "1.3.280"))
    patch_everywhere(monkeypatch, winegame, "stream", lambda *_a, **_kw: 0)
    return exe


class _DummyEvent:
    def is_set(self) -> bool:
        return False


def _make_ctx(tmp_path: Path, kind: str, profile: dict, events: list):
    ctx = make_context(tmp_path, kind, profile)
    ctx.emit = events.append
    return ctx


def _header_lines(events) -> list[str]:
    return [e.message for e in events if e.kind == "log" and "runner:" in e.message]


# ---- graphicsapi.describe_launch / override_choice -----------------------------------------
def test_describe_launch_returns_none_for_games_without_a_choice():
    assert graphicsapi.describe_launch("direct-genshin", "dx12", ("-force-d3d12",)) is None
    assert graphicsapi.describe_launch("wine", "auto", ()) is None


@pytest.mark.parametrize(
    "kind,choice,expected_switch",
    [
        ("direct-pgr", "dx12", "-force-d3d12"),
        ("direct-pgr", "dx11", "-force-d3d11"),
        ("direct-wuwa", "dx11", "-dx11"),
        ("direct-wuwa", "dx12", "-dx12"),
        ("direct-endfield", "vulkan", "-force-vulkan"),
        ("direct-zzz", "dx12", "-use-d3d12"),
        ("stellasora-yostar", "dx11", "-force-d3d11"),
    ],
)
def test_describe_launch_formats_explicit_choice_and_switch(kind, choice, expected_switch):
    assert graphicsapi.describe_launch(kind, choice) == (choice, f"{choice} ({expected_switch})")



def test_a_saved_stella_sora_dx12_choice_is_logged_as_dx11():
    """#2286 took DirectX 12 off Stella Sora: an old saved choice starts without an API switch."""
    assert graphicsapi.describe_launch("stellasora-yostar", "dx12") == ("dx11", "dx11")

@pytest.mark.parametrize("saved", [None, "", "auto", "dx9", 7])
def test_describe_launch_names_the_recommendation(saved):
    assert graphicsapi.describe_launch("direct-pgr", saved) == ("dx11", "dx11")


def test_describe_launch_reports_launch_args_override_over_auto():
    assert graphicsapi.describe_launch("direct-pgr", "auto", ("-popupwindow", "-force-d3d12")) == (
        "dx12",
        "dx11 (launch args force dx12)",
    )


def test_describe_launch_reports_launch_args_override_over_profile_choice():
    assert graphicsapi.describe_launch("direct-pgr", "dx11", ("-FORCE-D3D12",)) == (
        "dx12",
        "dx11 (launch args force dx12)",
    )


def test_describe_launch_uses_last_matching_switch_in_launch_args():
    assert graphicsapi.describe_launch("direct-wuwa", "auto", ("-dx11", "-dx12")) == (
        "dx12",
        "dx12 (launch args force dx12)",
    )


# ---- direct launch path (Proton/umu and Wine) ----------------------------------------------
@pytest.mark.parametrize("runner_kind", ["proton", "wine"])
def test_direct_launch_header_records_chosen_api_and_keeps_renderer_requested(
    tmp_path: Path, monkeypatch, runner_kind: str
):
    events = []
    ctx = _make_ctx(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
        events,
    )
    backend = get("direct-pgr")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, runner_kind=runner_kind)

    assert backend.launch() == 0
    lines = _header_lines(events)
    assert len(lines) == 1
    header = lines[0]
    assert "graphics_api: dx12 (-force-d3d12)" in header
    assert "requested auto" in header  # the renderer setting, not the API


def test_direct_launch_header_records_launch_args_override(tmp_path: Path, monkeypatch):
    events = []
    ctx = _make_ctx(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "launch_args": "-force-d3d12",
        },
        events,
    )
    backend = get("direct-pgr")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, runner_kind="proton")

    assert backend.launch() == 0
    header = _header_lines(events)[0]
    assert "graphics_api: dx11 (launch args force dx12)" in header
    assert "requested auto" in header  # the renderer setting, not the API


def test_direct_launch_header_names_the_recommendation(tmp_path: Path, monkeypatch):
    events = []
    ctx = _make_ctx(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
        },
        events,
    )
    backend = get("direct-pgr")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, runner_kind="proton")

    assert backend.launch() == 0
    header = _header_lines(events)[0]
    assert "graphics_api: dx11" in header
    assert "requested auto" in header


# ---- publisher launcher launch path (Proton/umu and Wine) ----------------------------------
@pytest.mark.parametrize("runner_kind", ["proton", "wine"])
def test_launcher_launch_header_records_chosen_api_and_keeps_renderer_requested(
    tmp_path: Path, monkeypatch, runner_kind: str
):
    events = []
    ctx = _make_ctx(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
        events,
    )
    backend = get("direct-pgr")(ctx)
    exe = _setup_launch(tmp_path, monkeypatch, backend, runner_kind=runner_kind)
    monkeypatch.setattr(backend, "direct_mode", lambda: False)
    monkeypatch.setattr(backend, "find_launcher", lambda: exe)

    assert backend.launch() == 0
    header = _header_lines(events)[0]
    assert "graphics_api: dx12 (-force-d3d12)" in header
    assert "requested auto" in header  # the renderer setting, not the API


def test_launcher_launch_header_records_launch_args_override(tmp_path: Path, monkeypatch):
    events = []
    ctx = _make_ctx(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "launch_args": "-force-d3d12",
        },
        events,
    )
    backend = get("direct-pgr")(ctx)
    exe = _setup_launch(tmp_path, monkeypatch, backend, runner_kind="proton")
    monkeypatch.setattr(backend, "direct_mode", lambda: False)
    monkeypatch.setattr(backend, "find_launcher", lambda: exe)

    assert backend.launch() == 0
    header = _header_lines(events)[0]
    assert "graphics_api: dx11 (launch args force dx12)" in header
    assert "requested auto" in header  # the renderer setting, not the API


# ---- games without a Graphics API choice show nothing new ----------------------------------
def test_games_without_graphics_api_choice_show_nothing_new(tmp_path: Path, monkeypatch):
    events = []
    ctx = _make_ctx(
        tmp_path,
        "direct-genshin",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
        },
        events,
    )
    backend = get("direct-genshin")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, runner_kind="proton")

    assert backend.launch() == 0
    header = _header_lines(events)[0]
    assert "graphics_api:" not in header
    assert "requested auto" in header


def test_wine_backend_runner_line_unchanged_without_choice_and_records_when_in_table(
    tmp_path: Path,
):
    plain = WineBackend(make_context(tmp_path, "wine", {}))
    assert "graphics_api:" not in plain._runner_line(None)

    class _PgrWine(WineBackend):
        kind = "direct-pgr"

    custom = _PgrWine(make_context(tmp_path, "direct-pgr", {"graphics_api": "dx12"}))
    assert "graphics_api: dx12 (-force-d3d12)" in custom._runner_line(None)
