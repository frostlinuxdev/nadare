# SPDX-License-Identifier: GPL-3.0-or-later
"""#2284 step 2: observe which Graphics API a game actually used.

Covers:
1. Per-PID ``/proc/<pid>/maps`` classification where a real D3D12 module wins over DXVK in the
   same process, Wine's own ``libvkd3d-shader``/``libvkd3d-utils`` do not count as VKD3D-Proton,
   and multi-PID scans pick the game process's renderer instead of joining maps into one blob.
2. Pure game-log parsers for Unity ``Player.log`` and Unreal ``Saved/Logs/*.log``.
3. Recording ``observed <id> (maps|game log)`` or ``observed unknown`` next to the chosen API in
   the run log (including Automatic launches), silently and without raising on unreadable paths.
"""

from __future__ import annotations

import os
import time
from contextlib import nullcontext
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe
from _parts_patch import patch_everywhere

from nadare.backends import winegame
from nadare.backends.wine import WineBackend
from nadare.backends.winegame import WineGameBackend
from nadare.core import gamelogs, graphics, graphicsapi, protoncmd
from nadare.core.backends import get


def _fake_proc(root: Path, pid: int, maps: str) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    (entry / "maps").write_text(maps, encoding="utf-8")


# ---- 1. classify_maps / detect_renderer ----------------------------------------------------
def test_classify_maps_prefers_d3d12core_over_dxvk_in_same_process() -> None:
    """DX12 games load DXVK's dxgi/d3d11 alongside VKD3D-Proton's d3d12core (#2284)."""
    maps = (
        "/usr/lib/dxvk/dxgi.dll\n"
        "/usr/lib/dxvk/d3d11.dll\n"
        "/pfx/drive_c/windows/system32/d3d12core.dll\n"
        "/usr/lib/libvulkan.so.1\n"
    )
    assert graphics.classify_maps(maps) == "VKD3D on Vulkan"


def test_classify_maps_prefers_vkd3d_proton_over_dxvk_in_same_process() -> None:
    maps = (
        "/runner/lib/dxvk/dxgi.dll\n"
        "/runner/lib/vkd3d-proton/d3d12.dll\n"
    )
    assert graphics.classify_maps(maps) == "VKD3D on Vulkan"


def test_detect_renderer_two_pids_launcher_dxvk_and_game_dxvk_plus_d3d12core(
    tmp_path: Path,
) -> None:
    """Launcher with DXVK only + game with DXVK and d3d12core -> VKD3D on Vulkan (#2284)."""
    root = tmp_path / "proc"
    _fake_proc(
        root,
        100,
        "/usr/lib/dxvk/dxgi.dll\n/usr/lib/dxvk/d3d11.dll\n/usr/lib/libvulkan.so.1\n",
    )
    _fake_proc(
        root,
        200,
        (
            "/usr/lib/dxvk/dxgi.dll\n"
            "/usr/lib/dxvk/d3d11.dll\n"
            "/pfx/drive_c/windows/system32/d3d12core.dll\n"
            "/usr/lib/libvulkan.so.1\n"
        ),
    )
    assert graphics.detect_renderer([100, 200], proc_root=root) == "VKD3D on Vulkan"
    assert graphics.detect_renderer([200, 100], proc_root=root) == "VKD3D on Vulkan"


def test_detect_renderer_single_pid_wine_vkd3d_shader_plus_dxvk_is_dxvk(tmp_path: Path) -> None:
    """Wine's libvkd3d-shader/-utils are not VKD3D-Proton (#2284)."""
    root = tmp_path / "proc"
    _fake_proc(
        root,
        300,
        (
            "/runner/files/lib/vkd3d/x86_64-windows/libvkd3d-shader-1.dll\n"
            "/runner/files/lib/vkd3d/x86_64-windows/libvkd3d-utils-1.dll\n"
            "/usr/lib/dxvk/dxgi.dll\n"
            "/usr/lib/dxvk/d3d11.dll\n"
        ),
    )
    assert graphics.detect_renderer([300], proc_root=root) == "DXVK on Vulkan"


def test_detect_renderer_classifies_each_pid_without_cross_process_splicing(
    tmp_path: Path,
) -> None:
    """A launcher with d3d11+wined3d (unknown) + a helper with libvulkan must not become WineD3D."""
    root = tmp_path / "proc"
    _fake_proc(
        root,
        10,
        "/pfx/drive_c/windows/system32/d3d11.dll\n/runner/wine/wined3d.dll\n",
    )
    _fake_proc(root, 11, "/usr/lib/libvulkan.so.1\n")
    assert graphics.detect_renderer([10, 11], proc_root=root) == "Vulkan"


def test_detect_renderer_preference_order_across_pids(tmp_path: Path) -> None:
    """Per-PID preference: VKD3D > DXVK > WineD3D > Vulkan > OpenGL > unknown (#2284)."""
    root = tmp_path / "proc"
    _fake_proc(root, 1, "nothing here")
    _fake_proc(root, 2, "/usr/lib/libGL.so.1")
    _fake_proc(root, 3, "/usr/lib/libvulkan.so.1")
    _fake_proc(root, 4, "/pfx/system32/wined3d.dll")
    _fake_proc(root, 5, "/usr/lib/dxvk/d3d11.dll")
    _fake_proc(root, 6, "/pfx/system32/d3d12core.dll")

    assert graphics.detect_renderer([1, 2], proc_root=root) == "OpenGL"
    assert graphics.detect_renderer([2, 3], proc_root=root) == "Vulkan"
    assert graphics.detect_renderer([3, 4], proc_root=root) == "WineD3D on OpenGL"
    assert graphics.detect_renderer([4, 5], proc_root=root) == "DXVK on Vulkan"
    assert graphics.detect_renderer([5, 6], proc_root=root) == "VKD3D on Vulkan"


# ---- 2. Game log parsers (Unity & Unreal) --------------------------------------------------
def test_parse_unity_log_detects_dx11() -> None:
    snippet = (
        "Initialize engine version: 2022.3.20f1 (1234567890ab)\n"
        "GfxDevice: creating device client; threaded=1; jobified=0\n"
        "Direct3D:\n"
        "    Version:  Direct3D 11.0 [level 11.1]\n"
        "    Renderer: AMD Radeon RX 7800 XT (ID=0x747e)\n"
        "    Vendor:   ATI\n"
        "    VRAM:     16368 MB\n"
    )
    assert graphicsapi.parse_unity_log(snippet) == "dx11"


def test_parse_unity_log_detects_dx12() -> None:
    snippet = (
        "GfxDevice: creating device client; threaded=1; jobified=0\n"
        "Direct3D:\n"
        "    Version:  Direct3D 12.0 [level 12.1]\n"
        "    Renderer: AMD Radeon RX 7800 XT (ID=0x747e)\n"
    )
    assert graphicsapi.parse_unity_log(snippet) == "dx12"


def test_parse_unity_log_detects_vulkan() -> None:
    snippet = (
        "GfxDevice: creating device client; threaded=1; jobified=1\n"
        "Vulkan:\n"
        "    Renderer: AMD Radeon RX 7800 XT (RADV NAVI32)\n"
        "    Vendor:   AMD\n"
        "    Version:  1.3.289\n"
    )
    assert graphicsapi.parse_unity_log(snippet) == "vulkan"


def test_parse_unity_log_detects_vulkan_api_version_line() -> None:
    snippet = (
        "GfxDevice: creating device client; threaded=1; jobified=1\n"
        "Vulkan API version 1.3.289\n"
    )
    assert graphicsapi.parse_unity_log(snippet) == "vulkan"


def test_parse_unity_log_detects_systeminfo_device_type() -> None:
    assert graphicsapi.parse_unity_log("SystemInfo.graphicsDeviceType: Direct3D12\n") == "dx12"
    assert graphicsapi.parse_unity_log("SystemInfo.graphicsDeviceType: Direct3D11\n") == "dx11"
    assert graphicsapi.parse_unity_log("SystemInfo.graphicsDeviceType: Vulkan\n") == "vulkan"


def test_parse_unity_log_returns_none_on_garbage() -> None:
    assert graphicsapi.parse_unity_log("") is None
    assert graphicsapi.parse_unity_log("random text\nno renderer here\n12345\n") is None
    assert graphicsapi.parse_unity_log("User asked about Direct3D 12 in chat\n") is None


def test_parse_unreal_log_detects_d3d12_and_d3d11() -> None:
    d3d12_rhi = (
        "[2026.12.06-18.00.01:123][  0]LogInit: Display: Running engine for game: Client\n"
        "[2026.12.06-18.00.01:200][  0]LogRHI: RHI: D3D12\n"
    )
    d3d11_default = (
        "[2026.12.06-18.00.01:123][  0]LogInit: Using Default RHI: D3D11\n"
    )
    d3d12_cat = (
        "[2026.12.06-18.00.02:010][  0]LogD3D12RHI: Found D3D12 adapter 0: AMD Radeon RX 7800 XT\n"
    )
    d3d11_cat = (
        "[2026.12.06-18.00.02:010][  0]LogD3D11RHI: Found D3D11 adapter 0: AMD Radeon RX 7800 XT\n"
    )
    assert graphicsapi.parse_unreal_log(d3d12_rhi) == "dx12"
    assert graphicsapi.parse_unreal_log(d3d11_default) == "dx11"
    assert graphicsapi.parse_unreal_log(d3d12_cat) == "dx12"
    assert graphicsapi.parse_unreal_log(d3d11_cat) == "dx11"


def test_parse_unreal_log_uses_last_rhi_on_fallback() -> None:
    fallback = (
        "[2026.12.06-18.00.01:100][  0]LogD3D12RHI: Warning: D3D12 init failed\n"
        "[2026.12.06-18.00.01:200][  0]LogInit: Using Default RHI: D3D11\n"
    )
    assert graphicsapi.parse_unreal_log(fallback) == "dx11"


def test_parse_unreal_log_returns_none_on_garbage() -> None:
    assert graphicsapi.parse_unreal_log("") is None
    assert graphicsapi.parse_unreal_log("completely unrelated log lines\n") is None


# ---- 3. Run log recording (chosen + observed) ----------------------------------------------
class _StubProbe:
    def __init__(self, result: str | None) -> None:
        self.result = result

    def start(self):
        return self

    def stop(self):
        return None

    def join(self, timeout=None):
        return None


class _DummyEvent:
    def is_set(self) -> bool:
        return False


def _setup_launch(
    tmp_path: Path,
    monkeypatch,
    backend: WineGameBackend,
    *,
    probe_result: str | None = None,
    on_stream=None,
) -> Path:
    install = tmp_path / "game"
    install.mkdir(parents=True, exist_ok=True)
    exe = backend.direct_target() or (
        install / (getattr(backend, "direct_exe", None) or "Game.exe")
    )
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True, exist_ok=True)
    proton = tmp_path / "proton-runner"
    proton.mkdir(exist_ok=True)
    write_exe(proton / "proton")
    umu = write_exe(tmp_path / "umu-run")
    backend.ctx.profile["umu_binary"] = str(umu)

    monkeypatch.setattr(backend, "resolve_runner", lambda: (str(proton), "proton"))
    monkeypatch.setattr(protoncmd, "proton_argv", lambda args, **_kw: [str(umu), *args])
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda **_kw: None)
    monkeypatch.setattr(backend, "_run_vcredist", lambda **_kw: None)
    monkeypatch.setattr(backend, "_secure_wrap", lambda argv, env: (argv, env))
    monkeypatch.setattr(backend, "_record_polite_stop", lambda *_a, **_kw: None)
    monkeypatch.setattr(backend, "_log_launch_details", lambda _env: None)
    monkeypatch.setattr(backend, "_renderer_probe", lambda: _StubProbe(probe_result))
    monkeypatch.setattr(backend, "_run_lock", lambda: nullcontext())
    monkeypatch.setattr(
        backend, "_game_process_watch", lambda *_a, **_kw: nullcontext(_DummyEvent())
    )
    monkeypatch.setattr(graphics, "dxvk_ok", lambda: True)
    monkeypatch.setattr(graphics, "vulkan_info", lambda **_k: graphics.VulkanInfo(True, "1.3.280"))

    def fake_stream(*_a, **_kw) -> int:
        if on_stream is not None:
            on_stream()
        return 0

    patch_everywhere(monkeypatch, winegame, "stream", fake_stream)
    return exe


def _observed_lines(events) -> list[str]:
    return [
        e.message
        for e in events
        if e.kind == "log" and e.message.startswith("graphics_api: chosen ")
    ]


def test_runlog_records_chosen_and_observed_from_maps(tmp_path: Path, monkeypatch) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
    )
    ctx.emit = events.append
    backend = get("direct-pgr")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, probe_result="VKD3D on Vulkan")

    assert backend.launch() == 0
    lines = _observed_lines(events)
    assert lines == [
        "graphics_api: chosen dx12 (-force-d3d12), observed dx12 (maps, guess from loaded modules)"
    ]
    # Silent to the player: no status/notice events added for observed API.
    assert not any(e.kind == "status" for e in events)


def test_runlog_records_chosen_and_observed_from_game_log(tmp_path: Path, monkeypatch) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
    )
    ctx.emit = events.append
    backend = get("direct-pgr")(ctx)

    def write_player_log() -> None:
        log = (
            tmp_path
            / "prefix"
            / "drive_c"
            / "users"
            / "steamuser"
            / "AppData"
            / "LocalLow"
            / "Kuro"
            / "PGR"
            / "Player.log"
        )
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            "Direct3D:\n    Version:  Direct3D 11.0 [level 11.1]\n",
            encoding="utf-8",
        )

    _setup_launch(
        tmp_path,
        monkeypatch,
        backend,
        probe_result="VKD3D on Vulkan",
        on_stream=write_player_log,
    )

    assert backend.launch() == 0
    assert _observed_lines(events) == [
        "graphics_api: chosen dx12 (-force-d3d12), observed dx11 (game log)"
    ]


def test_runlog_automatic_launch_still_writes_observed_line(tmp_path: Path, monkeypatch) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-pgr",
        {
            "graphics_api": "auto",
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
        },
    )
    ctx.emit = events.append
    backend = get("direct-pgr")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, probe_result="DXVK on Vulkan")

    assert backend.launch() == 0
    assert _observed_lines(events) == [
        "graphics_api: chosen dx11, observed dx11 (maps, guess from loaded modules)"
    ]


def test_runlog_writes_observed_unknown_and_never_raises_when_unreadable(
    tmp_path: Path, monkeypatch
) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-wuwa",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
    )
    ctx.emit = events.append
    backend = get("direct-wuwa")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, probe_result=None)

    def broken_find(*_a, **_kw):
        raise PermissionError("unreadable prefix")

    monkeypatch.setattr(gamelogs, "find", broken_find)

    assert backend.launch() == 0
    assert _observed_lines(events) == ["graphics_api: chosen dx12 (-dx12), observed unknown"]


def test_runlog_ignores_stale_game_log_from_earlier_run(tmp_path: Path, monkeypatch) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
    )
    ctx.emit = events.append
    backend = get("direct-pgr")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, probe_result=None)

    old_log = (
        tmp_path
        / "prefix"
        / "drive_c"
        / "users"
        / "steamuser"
        / "AppData"
        / "LocalLow"
        / "Kuro"
        / "PGR"
        / "Player.log"
    )
    old_log.parent.mkdir(parents=True, exist_ok=True)
    old_log.write_text("Direct3D:\n    Version:  Direct3D 11.0\n", encoding="utf-8")
    old_time = time.time() - 3600
    os.utime(old_log, (old_time, old_time))

    assert backend.launch() == 0
    assert _observed_lines(events) == [
        "graphics_api: chosen dx12 (-force-d3d12), observed unknown"
    ]


def test_runlog_launcher_path_also_records_observed(tmp_path: Path, monkeypatch) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-pgr",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
    )
    ctx.emit = events.append
    backend = get("direct-pgr")(ctx)
    exe = _setup_launch(tmp_path, monkeypatch, backend, probe_result="VKD3D on Vulkan")
    monkeypatch.setattr(backend, "direct_mode", lambda: False)
    monkeypatch.setattr(backend, "find_launcher", lambda: exe)

    assert backend.launch() == 0
    assert _observed_lines(events) == [
        "graphics_api: chosen dx12 (-force-d3d12), observed dx12 (maps, guess from loaded modules)"
    ]


def test_games_without_graphics_api_choice_do_not_emit_observed_line(
    tmp_path: Path, monkeypatch
) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-genshin",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
        },
    )
    ctx.emit = events.append
    backend = get("direct-genshin")(ctx)
    _setup_launch(tmp_path, monkeypatch, backend, probe_result="DXVK on Vulkan")

    assert backend.launch() == 0
    assert _observed_lines(events) == []


def test_wine_backend_records_observed_api_when_in_table(tmp_path: Path, monkeypatch) -> None:
    class _PgrWine(WineBackend):
        kind = "direct-pgr"

    events = []
    ctx = make_context(
        tmp_path,
        "direct-pgr",
        {
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx12",
        },
    )
    ctx.emit = events.append
    backend = _PgrWine(ctx)
    backend._renderer = "VKD3D on Vulkan"
    backend._launch_wall_start = time.time()
    backend._log_observed_graphics_api()
    assert _observed_lines(events) == [
        "graphics_api: chosen dx12 (-force-d3d12), observed dx12 (maps, guess from loaded modules)"
    ]


def test_observation_error_never_escapes_launch_teardown(tmp_path: Path, monkeypatch) -> None:
    # The observed line is written in the launch's finally block: an error there would hide the
    # game's real exit result (#2284).
    class _PgrWine(WineBackend):
        kind = "direct-pgr"

    def boom(*_a, **_k):
        raise RuntimeError("table broken")

    monkeypatch.setattr(graphicsapi, "describe_launch", boom)
    ctx = make_context(
        tmp_path, "direct-pgr", {"prefix": str(tmp_path / "prefix"), "graphics_api": "dx12"}
    )
    events = []
    ctx.emit = events.append
    backend = _PgrWine(ctx)
    backend._log_observed_graphics_api()
    assert _observed_lines(events) == []


# ---- maps and logs seen with D3D11/D3D9, native Vulkan, WineD3D and real VKD3D ----
def _maps(*paths: str) -> str:
    """A realistic ``/proc/<pid>/maps`` blob with one mapped module per line."""
    return "".join(
        f"7f00{index:04x}-7f00{index + 1:04x} r-xp 00000000 08:01 {index + 10} {path}\n"
        for index, path in enumerate(paths)
    )


def test_classify_maps_ignores_the_games_own_d3d12core_when_dxvk_draws() -> None:
    """Silver Palace ships D3D12Core.dll (Agility SDK) even in a D3D11/DXVK run."""
    maps = _maps(
        "/games/Nadare/Silver Palace/prefix/pfx/drive_c/windows/system32/d3d11.dll",
        "/games/Nadare/Silver Palace/prefix/pfx/drive_c/windows/system32/dxgi.dll",
        "/games/Nadare/Silver Palace/game/SilverPalace/Binaries/Win64/D3D12Core.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "DXVK on Vulkan"


def test_classify_maps_ignores_game_d3d12core_even_if_the_d3d12_stub_is_mapped() -> None:
    """A D3D11 game can probe D3D12 (mapping d3d12.dll) but still draw with DXVK.

    VKD3D-Proton needs its own d3d12core.dll; the game folder's Agility SDK copy is not it.
    """
    maps = _maps(
        "/games/Nadare/Silver Palace/prefix/pfx/drive_c/windows/system32/d3d11.dll",
        "/games/Nadare/Silver Palace/prefix/pfx/drive_c/windows/system32/dxgi.dll",
        "/games/Nadare/Silver Palace/prefix/pfx/drive_c/windows/system32/d3d12.dll",
        "/games/Nadare/Silver Palace/game/SilverPalace/Binaries/Win64/D3D12Core.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "DXVK on Vulkan"


def test_classify_maps_still_detects_real_vkd3d_with_dxvk_dlls_loaded() -> None:
    maps = _maps(
        "/pfx/drive_c/windows/system32/d3d12.dll",
        "/pfx/drive_c/windows/system32/d3d12core.dll",
        "/pfx/drive_c/windows/system32/dxgi.dll",
        "/pfx/drive_c/windows/system32/d3d11.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "VKD3D on Vulkan"


def test_classify_maps_native_vulkan_with_a_game_d3d12core_is_vulkan() -> None:
    maps = _maps(
        "/pfx/drive_c/Games/ArknightsEndfield/D3D12Core.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "Vulkan"


def test_classify_maps_bare_d3d12_loader_with_vulkan_is_ambiguous() -> None:
    """Unity/Proton can load d3d12.dll to probe support; without d3d12core it proves nothing."""
    maps = _maps(
        "/pfx/drive_c/windows/system32/d3d12.dll",
        "/runner/files/lib/wine/x86_64-windows/winevulkan.dll",
        "/runner/files/lib/wine/x86_64-windows/vulkan-1.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "unknown"


def test_classify_maps_dxvk_d3d9_from_prefix_copies() -> None:
    maps = _maps(
        "/pfx/drive_c/windows/system32/d3d9.dll",
        "/pfx/drive_c/windows/system32/dxgi.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "DXVK on Vulkan"


def test_classify_maps_wined3d_with_its_d3d11_and_opengl_is_wined3d() -> None:
    maps = _maps(
        "/pfx/drive_c/windows/system32/d3d11.dll",
        "/pfx/drive_c/windows/system32/dxgi.dll",
        "/runner/files/lib/wine/x86_64-windows/wined3d.dll",
        "/usr/lib/libGL.so.1",
        "/usr/lib/libEGL.so.1",
    )
    assert graphics.classify_maps(maps) == "WineD3D on OpenGL"


def test_parse_unity_log_detects_vulkan_init_lines() -> None:
    snippet = (
        "Initialize engine version: 2022.3.50f1 (1234567890ab)\n"
        "GfxDevice: creating device client; threaded=1; jobified=1\n"
        "[Vulkan init] extensions: count=18\n"
        "[Vulkan init] extensions: name=VK_KHR_surface\n"
    )
    assert graphicsapi.parse_unity_log(snippet) == "vulkan"


def test_parse_unity_log_detects_vulkan_swapchain_colorspace() -> None:
    snippet = (
        "  supported format: 64 (colorspace: 1000104013)\n"
        "  supported format: 44 (colorspace: 1000104001)\n"
    )
    assert graphicsapi.parse_unity_log(snippet) == "vulkan"
    assert graphicsapi.parse_unity_log("supported format: 64 (colorspace: 0)") is None


def test_observe_api_prefers_the_endfield_game_log_over_a_d3d12_maps_probe(
    tmp_path: Path,
) -> None:
    prefix = tmp_path / "prefix"
    log = prefix / "drive_c/users/steamuser/AppData/LocalLow/Gryphline/Endfield/Player.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "GfxDevice: creating device client; threaded=1; jobified=1\n"
        "[Vulkan init] extensions: count=18\n",
        encoding="utf-8",
    )
    assert graphicsapi.observe_api("VKD3D on Vulkan", prefix=prefix) == ("vulkan", "game log")


def test_runlog_endfield_native_vulkan_is_recorded_from_its_player_log(
    tmp_path: Path, monkeypatch
) -> None:
    events = []
    ctx = make_context(
        tmp_path,
        "direct-endfield",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "vulkan",
        },
    )
    ctx.emit = events.append
    backend = get("direct-endfield")(ctx)

    def write_player_log() -> None:
        log = (
            tmp_path
            / "prefix"
            / "drive_c"
            / "users"
            / "steamuser"
            / "AppData"
            / "LocalLow"
            / "Gryphline"
            / "Endfield"
            / "Player.log"
        )
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            "GfxDevice: creating device client; threaded=1; jobified=1\n"
            "[Vulkan init] extensions: count=18\n",
            encoding="utf-8",
        )

    _setup_launch(
        tmp_path,
        monkeypatch,
        backend,
        probe_result="VKD3D on Vulkan",
        on_stream=write_player_log,
    )
    monkeypatch.setattr(
        "nadare.backends.direct_games.endfield_shim.is_steam_build", lambda _folder: True
    )

    assert backend.launch() == 0
    assert _observed_lines(events) == [
        "graphics_api: chosen vulkan (-force-vulkan), observed vulkan (game log)"
    ]


def test_runlog_silver_palace_dx11_is_not_reported_as_dx12_from_maps(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "proc"
    maps = _maps(
        "/games/Nadare/Silver Palace/prefix/pfx/drive_c/windows/system32/d3d11.dll",
        "/games/Nadare/Silver Palace/prefix/pfx/drive_c/windows/system32/dxgi.dll",
        "/games/Nadare/Silver Palace/game/SilverPalace/Binaries/Win64/D3D12Core.dll",
        "/usr/lib/libvulkan.so.1",
    )
    _fake_proc(root, 4242, maps)
    label = graphics.detect_renderer([4242], proc_root=root)

    events = []
    ctx = make_context(
        tmp_path,
        "direct-silverpalace",
        {
            "install_dir": str(tmp_path / "game"),
            "prefix": str(tmp_path / "prefix"),
            "graphics_api": "dx11",
        },
    )
    ctx.emit = events.append
    backend = get("direct-silverpalace")(ctx)
    exe = _setup_launch(tmp_path, monkeypatch, backend, probe_result=label)
    monkeypatch.setattr(backend, "_direct_start_enabled", lambda: False)
    monkeypatch.setattr(backend, "_launcher_argv", lambda: [str(exe)])

    assert backend.launch() == 0
    assert _observed_lines(events) == [
        "graphics_api: chosen dx11 (-dx11), observed dx11 (maps, guess from loaded modules)"
    ]


def test_classify_maps_d3d12_stub_without_core_does_not_hide_dxvk() -> None:
    maps = _maps(
        "/pfx/drive_c/windows/system32/d3d11.dll",
        "/pfx/drive_c/windows/system32/dxgi.dll",
        "/pfx/drive_c/windows/system32/d3d12.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "DXVK on Vulkan"


def test_parse_unity_log_detects_vulkan_api_without_version_word() -> None:
    assert graphicsapi.parse_unity_log("Vulkan API 1.3.289\n") == "vulkan"
    assert graphicsapi.parse_unity_log("Vulkan: API 1.3.289\n") == "vulkan"


def test_classify_maps_d3d12_loader_with_only_dxgi_and_vulkan_is_ambiguous() -> None:
    maps = _maps(
        "/pfx/drive_c/windows/system32/d3d12.dll",
        "/pfx/drive_c/windows/system32/dxgi.dll",
        "/usr/lib/libvulkan.so.1",
    )
    assert graphics.classify_maps(maps) == "unknown"


def test_silver_palace_fatal_log_overrides_successful_wrapper(tmp_path, monkeypatch):
    from nadare.core.backends import BackendError

    folder = tmp_path / "game"
    ctx = make_context(tmp_path, "direct-silverpalace", {
        "install_dir": str(folder), "prefix": str(tmp_path / "prefix"), "graphics_api": "dx12",
    })
    backend = get("direct-silverpalace")(ctx)

    def crash():
        logs = folder / "SilverPalace/Saved/Logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "SilverPalace.log").write_text("LogRHI: Using RHI: D3D12\nFatal error!\n")

    exe = _setup_launch(tmp_path, monkeypatch, backend, probe_result="DXVK", on_stream=crash)
    monkeypatch.setattr(backend, "_direct_start_enabled", lambda: False)
    monkeypatch.setattr(backend, "_launcher_argv", lambda: [str(exe)])
    with pytest.raises(BackendError, match="crash"):
        backend.launch()


@pytest.mark.parametrize("choice,line,code,stopped,outcome", [
    ("dx12", "err: VK_ERROR_DEVICE_LOST", 1, False, "failed"),
    ("dx12", "err: VK_ERROR_DEVICE_LOST", 0, False, ""),
    ("dx12", "wine: Unhandled exception: page fault", 5, False, "failed"),
    ("dx12", "wine: Unhandled exception: page fault", 5, True, ""),
    ("dx12", "info: Presenter: Actual swapchain properties", 0, False, "fell back"),
    ("dx11", "info: Creating swapchain (800 x 600), BufferCount = 2", 0, False, "fell back"),
    ("auto", "err: VK_ERROR_DEVICE_LOST", 1, False, ""),
    ("dx12", "unrelated", 5, False, ""),
    ("dx12", "maps", 0, False, ""),
    ("dx12", "game log", 0, False, "fell back"),
])
def test_graphics_outcome(tmp_path, monkeypatch, choice, line, code, stopped, outcome):
    from nadare.core.config import Config
    from nadare.core.events import Event
    from nadare.gui import workers

    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("g", backend="direct-pgr", graphics_api=choice)
    worker = workers.BackendWorker(cfg, "g", "launch")
    received = []
    worker.backend_event.connect(received.append)
    monkeypatch.setattr(workers.launch_window, "watch", lambda *a, **k: nullcontext())

    def play(backend):
        worker._on_event(Event("log", line, data={"api_source": line, "observed_api": "dx11"}))
        if stopped:
            worker.cancel()
        return code

    monkeypatch.setattr(workers.launchgate, "play", play)
    assert worker._run_operation(object()) == code
    notices = [e for e in received if e.data.get("graphics_choice")]
    assert len(notices) == int(bool(outcome))
    if notices:
        assert outcome in notices[0].message and notices[0].data["graphics_choice"] == choice


def test_offer_automatic_requires_confirmation(tmp_path, qtbot, monkeypatch):
    from types import SimpleNamespace

    from PyQt6.QtWidgets import QMessageBox

    from nadare.core.config import Config
    from nadare.gui.main_window_parts.operations import OperationsMixin

    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("g", backend="direct-pgr", graphics_api="dx12")
    window = SimpleNamespace(config=cfg, _current_profile="", _game_title=lambda name: name)
    for answer in (QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes):
        monkeypatch.setattr(QMessageBox, "question", lambda *a, result=answer: result)
        OperationsMixin._offer_automatic(window, "g", "dx12", "Graphics API failed.")
        expected = "auto" if answer == QMessageBox.StandardButton.Yes else "dx12"
        assert cfg.profiles["g"]["graphics_api"] == expected
