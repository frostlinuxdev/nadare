# SPDX-License-Identifier: GPL-3.0-or-later
"""#1984: the launch log says which GPUs exist, and which one the game opened.

On a hybrid laptop the old ``gpu:`` line read like a statement about the running
game while it was the probe's pick. The fixtures here are recorded from a real
machine with an integrated and a discrete GPU: a ``vulkaninfo --summary`` text,
the ``nadare _vkprobe`` JSON, and the DRM ``uevent`` files. No test touches the
network, a real GPU or the real ``/proc``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe
from _parts_patch import patch_everywhere

from nadare.core import graphics

FIX = Path(__file__).parent / "fixtures" / "1984"

_GPUS = (
    "AMD Radeon RX 7900 XTX (RADV NAVI31)",
    "AMD Radeon RX 7800 XT (RADV NAVI32)",
    "Intel(R) UHD Graphics 730 (ADL-S GT1)",
)


def _summary() -> str:
    return (FIX / "vulkaninfo-summary.txt").read_text(encoding="utf-8")


def _probe() -> dict:
    return json.loads((FIX / "vkprobe.json").read_text(encoding="utf-8"))


def _fake_proc(root: Path, pid: int, links: dict[str, str], maps: str = "") -> None:
    entry = root / str(pid)
    (entry / "fd").mkdir(parents=True)
    for name, target in links.items():
        (entry / "fd" / name).symlink_to(target)
    if maps:
        (entry / "maps").write_text(maps, encoding="utf-8")


def _fake_sys(root: Path, node: str, uevent: str) -> None:
    device = root / node / "device"
    device.mkdir(parents=True)
    (device / "uevent").write_text(uevent, encoding="utf-8")


# ---- what the probes know ----------------------------------------------------
def test_recorded_hybrid_summary_keeps_every_gpu() -> None:
    info = graphics.parse_vulkan_summary(_summary())
    assert info.available
    # The highest-API device is still the one the renderer decision uses.
    assert info.device == _GPUS[0]
    assert info.devices == _GPUS


def test_recorded_probe_json_keeps_every_gpu() -> None:
    info = graphics._info_from_probe(_probe())
    assert info is not None
    assert info.device == _GPUS[0]
    assert info.devices == _GPUS  # llvmpipe is not a GPU


def test_gpu_line_lists_the_gpus_and_says_the_driver_chooses() -> None:
    info = graphics.parse_vulkan_summary(_summary())
    text = graphics.gpu_available_text(info, {})
    assert text == (
        f"{_GPUS[0]}; {_GPUS[1]}; {_GPUS[2]} (Vulkan 1.4.305); the driver chooses"
    )
    # One driver name would speak for every card; on a hybrid they differ.
    assert "radv" not in text


def test_gpu_line_names_the_variable_that_asks_for_a_device() -> None:
    info = graphics.parse_vulkan_summary(_summary())
    text = graphics.gpu_available_text(info, {"DXVK_FILTER_DEVICE_NAME": "Radeon RX 7800 XT"})
    assert text.endswith("; DXVK_FILTER_DEVICE_NAME is set")
    assert "driver chooses" not in text


def test_one_gpu_keeps_the_short_line_with_driver_and_version() -> None:
    """The nearest neighbour: an ordinary single-GPU machine loses nothing."""
    info = graphics.VulkanInfo(
        available=True,
        api_version="1.4.305",
        device="AMD Radeon RX 7800 XT",
        driver="radv",
    )
    assert graphics.gpu_available_text(info, {}) == "AMD Radeon RX 7800 XT (radv, Vulkan 1.4.305)"


def test_no_vulkan_still_says_so() -> None:
    assert graphics.gpu_available_text(graphics.VulkanInfo(False), {}) == "Vulkan unavailable"


# ---- the adapter the game opened ---------------------------------------------
def test_the_opened_render_node_gives_the_pci_id(tmp_path: Path) -> None:
    proc, sysroot = tmp_path / "proc", tmp_path / "sys"
    _fake_proc(
        proc,
        4242,
        {
            "0": "/dev/null",
            "3": "/dev/dri/card1",
            "4": "/dev/dri/renderD129",
            "5": "socket:[7]",
        },
    )
    _fake_sys(
        sysroot,
        "renderD129",
        (FIX / "uevent-renderD129.txt").read_text(encoding="utf-8"),
    )
    assert (
        graphics.opened_gpu_id([4242], proc_root=proc, sys_root=sysroot) == "1002:744c"
    )


def test_a_render_node_without_sysfs_falls_back_to_the_old_line(tmp_path: Path) -> None:
    proc, sysroot = tmp_path / "proc", tmp_path / "sys"
    _fake_proc(proc, 4242, {"4": "/dev/dri/renderD129"})
    assert graphics.opened_gpu_id([4242], proc_root=proc, sys_root=sysroot) is None
    assert graphics.renderer_text("DXVK on Vulkan", None) == "DXVK on Vulkan"


def test_the_game_process_wins_over_a_launcher_on_the_other_gpu(tmp_path: Path) -> None:
    """A launcher on the iGPU must not hide the card the DXVK game opened."""
    proc, sysroot = tmp_path / "proc", tmp_path / "sys"
    _fake_proc(proc, 100, {"3": "/dev/dri/renderD128"})
    _fake_sys(
        sysroot,
        "renderD128",
        (FIX / "uevent-renderD128.txt").read_text(encoding="utf-8"),
    )
    _fake_proc(
        proc,
        200,
        {"3": "/dev/dri/renderD129"},
        maps="/pfx/drive_c/windows/system32/d3d11.dll\n/usr/lib/libvulkan.so.1",
    )
    _fake_sys(
        sysroot,
        "renderD129",
        (FIX / "uevent-renderD129.txt").read_text(encoding="utf-8"),
    )
    assert graphics.opened_gpu_id([100, 200], proc_root=proc, sys_root=sysroot) == "1002:744c"


def test_a_process_without_a_render_node_has_no_device(tmp_path: Path) -> None:
    proc, sysroot = tmp_path / "proc", tmp_path / "sys"
    _fake_proc(proc, 4242, {"3": "socket:[7]", "4": "/dev/dri/card1"})
    assert graphics.opened_gpu_id([4242], proc_root=proc, sys_root=sysroot) is None


def test_an_unreadable_proc_has_no_device(tmp_path: Path) -> None:
    """The fallback: a restricted /proc or a PID namespace must not break the launch log."""
    assert (
        graphics.opened_gpu_id(
            [4242], proc_root=tmp_path / "no-proc", sys_root=tmp_path / "sys"
        )
        is None
    )


def test_renderer_text_names_the_device() -> None:
    assert (
        graphics.renderer_text("DXVK on Vulkan", "1002:731f")
        == "DXVK on Vulkan, device 1002:731f"
    )


# ---- the launch log ----------------------------------------------------------
def _backend(tmp_path: Path):
    from nadare.backends.launcher import NikkeBackend

    values = {
        "prefix": str(tmp_path / "prefix"),
        "wine_binary": "/usr/bin/wine",
        "secure_mode": False,
    }
    write_exe(
        tmp_path / "prefix" / "drive_c" / "NIKKE" / "Launcher" / "nikke_launcher.exe", "MZ"
    )
    ctx = make_context(tmp_path, "launcher-nikke", values)
    events: list = []
    ctx.emit = events.append
    return NikkeBackend(ctx), events


def _messages(events) -> list[str]:
    return [str(getattr(e, "message", "")) for e in events]


def test_the_renderer_line_names_the_adapter_the_game_opened(tmp_path, monkeypatch) -> None:
    from nadare.backends.winegame_parts import launching

    monkeypatch.setattr(launching, "scan_pids", lambda *_a, **_k: [4242])
    monkeypatch.setattr(graphics, "opened_gpu_id", lambda *_a, **_k: "1002:731f")
    backend, events = _backend(tmp_path)
    probe = backend._renderer_probe()
    probe.on_result("DXVK on Vulkan")
    assert _messages(events) == ["renderer: DXVK on Vulkan, device 1002:731f"]


def test_the_renderer_line_stays_short_when_no_device_is_known(tmp_path, monkeypatch) -> None:
    from nadare.backends.winegame_parts import launching

    monkeypatch.setattr(launching, "scan_pids", lambda *_a, **_k: [4242])
    monkeypatch.setattr(graphics, "opened_gpu_id", lambda *_a, **_k: None)
    backend, events = _backend(tmp_path)
    backend._renderer_probe().on_result("DXVK on Vulkan")
    assert _messages(events) == ["renderer: DXVK on Vulkan"]


def test_the_renderer_line_survives_a_failing_device_lookup(tmp_path, monkeypatch) -> None:
    from nadare.backends.winegame_parts import launching

    def boom(*_a, **_k):
        raise OSError("no /proc")

    monkeypatch.setattr(launching, "scan_pids", lambda *_a, **_k: [4242])
    monkeypatch.setattr(graphics, "opened_gpu_id", boom)
    backend, events = _backend(tmp_path)
    backend._renderer_probe().on_result("DXVK on Vulkan")
    assert _messages(events) == ["renderer: DXVK on Vulkan"]


@pytest.fixture
def quiet_launch(monkeypatch):
    from nadare.backends import winegame as wg

    patch_everywhere(monkeypatch, wg, "stream", lambda *a, **k: 0)
    monkeypatch.setattr(
        wg.WineGameBackend, "_ensure_default_runner", lambda self, strict=False: None
    )


def test_a_hybrid_launch_lists_every_gpu_and_says_the_driver_chooses(
    tmp_path, quiet_launch, monkeypatch
) -> None:
    info = graphics.parse_vulkan_summary(_summary())
    monkeypatch.setattr(graphics, "vulkan_info", lambda **_k: info)
    backend, events = _backend(tmp_path)
    backend.launch()
    lines = [m for m in _messages(events) if m.startswith("gpu available: ")]
    assert len(lines) == 1
    assert _GPUS[0] in lines[0] and _GPUS[2] in lines[0]
    assert lines[0].endswith("the driver chooses")
