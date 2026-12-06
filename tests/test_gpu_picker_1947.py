# SPDX-License-Identifier: GPL-3.0-or-later
"""#1947: the global GPU setting picks the card a game runs on.

The list comes from the GPUs the Vulkan probe already found (#1984), joined with
the DRM cards in ``/sys/class/drm`` for the PCI address. No test touches a real
GPU, ``/sys`` or ``/proc``: the probe answer and the sysfs uevent files are fakes.
"""

from __future__ import annotations

import ctypes
from pathlib import Path
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context, write_exe
from _parts_patch import patch_everywhere

from nadare.core import graphics, vkprobe

FIX = Path(__file__).parent / "fixtures" / "1984"

AMD = graphics.VulkanGpu("AMD Radeon RX 7900 XTX (RADV NAVI31)", "discrete", "1002", "744c")
AMD2 = graphics.VulkanGpu("AMD Radeon RX 7800 XT (RADV NAVI32)", "discrete", "1002", "747e")
INTEL = graphics.VulkanGpu("Intel(R) UHD Graphics 730 (ADL-S GT1)", "integrated", "8086", "4692")
NVIDIA = graphics.VulkanGpu("NVIDIA GeForce RTX 3060", "discrete", "10de", "2504")


def _card(root: Path, name: str, ids: str, slot: str, driver: str = "amdgpu") -> None:
    device = root / name / "device"
    device.mkdir(parents=True)
    (device / "uevent").write_text(
        f"DRIVER={driver}\nPCI_CLASS=30000\nPCI_ID={ids.upper()}\n"
        f"PCI_SLOT_NAME={slot}\n",
        encoding="utf-8",
    )


def _two_amd_cards(root: Path) -> None:
    _card(root, "card0", "1002:744c", "0000:03:00.0")
    _card(root, "card1", "1002:747e", "0000:04:00.0")
    # A connector entry is not a card.
    (root / "card0-eDP-1").mkdir(parents=True)


# ---- the list the picker shows ----------------------------------------------
def test_the_picker_lists_the_probed_gpus_with_their_pci_address(tmp_path: Path) -> None:
    _two_amd_cards(tmp_path)
    info = graphics.VulkanInfo(available=True, gpus=(AMD, AMD2))
    gpus = graphics.enumerate_gpus(info=info, root=tmp_path)
    assert [(g.name, g.kind) for g in gpus] == [
        (AMD.name, "discrete"),
        (AMD2.name, "discrete"),
    ]
    # The key names the card, not its position in the list.
    assert gpus[0].key == "0000:03:00.0|1002:744c"
    assert gpus[1].key == "0000:04:00.0|1002:747e"


def test_the_card_kind_comes_from_the_probe(tmp_path: Path) -> None:
    _card(tmp_path, "card0", "8086:4692", "0000:00:02.0", driver="i915")
    info = graphics.VulkanInfo(available=True, gpus=(INTEL,))
    (gpu,) = graphics.enumerate_gpus(info=info, root=tmp_path)
    assert (gpu.name, gpu.kind, gpu.driver) == (INTEL.name, "integrated", "i915")


def test_two_identical_cards_keep_separate_keys(tmp_path: Path) -> None:
    """DXVK_FILTER_DEVICE_NAME cannot tell twins apart; the PCI address can."""
    _card(tmp_path, "card0", "1002:744c", "0000:03:00.0")
    _card(tmp_path, "card1", "1002:744c", "0000:04:00.0")
    twin = graphics.VulkanGpu("AMD Radeon RX 7900 XTX", "discrete", "1002", "744c")
    info = graphics.VulkanInfo(available=True, gpus=(twin, twin))
    gpus = graphics.enumerate_gpus(info=info, root=tmp_path)
    assert [g.key for g in gpus] == ["0000:03:00.0|1002:744c", "0000:04:00.0|1002:744c"]


def test_a_system_without_drm_cards_lists_nothing(tmp_path: Path) -> None:
    info = graphics.VulkanInfo(available=True, gpus=(AMD,))
    assert graphics.enumerate_gpus(info=info, root=tmp_path / "no-sys") == ()


def test_the_probe_answer_carries_the_vendor_and_device_ids() -> None:
    summary = (FIX / "vulkaninfo-summary.txt").read_text(encoding="utf-8")
    info = graphics.parse_vulkan_summary(summary)
    assert [(g.vendor, g.device) for g in info.gpus] == [
        ("1002", "744c"),
        ("1002", "747e"),
        ("8086", "4692"),
    ]


def test_the_helper_process_reports_the_device_id() -> None:
    data = bytearray(4096)
    fields = (ctypes.c_uint32 * 5).from_buffer(data)
    fields[0] = (1 << 22) | (4 << 12) | 312
    fields[2] = 0x10DE
    fields[3] = 0x2504
    fields[4] = 2  # discrete
    name = b"NVIDIA GeForce RTX 3060\0"
    data[20 : 20 + len(name)] = name
    buffer = ctypes.create_string_buffer(bytes(data), len(data))
    assert vkprobe.device_entry(buffer) == {
        "name": "NVIDIA GeForce RTX 3060",
        "api": "1.4.312",
        "type": "discrete",
        "vendor": 0x10DE,
        "device": 0x2504,
    }


# ---- the environment the choice sets ---------------------------------------
MESA_CARD = graphics.GpuDevice(
    name="AMD Radeon RX 7900 XTX", kind="discrete", pci="0000:03:00.0", ids="1002:744c"
)
INTEL_CARD = graphics.GpuDevice(
    name="Intel UHD Graphics 730", kind="integrated", pci="0000:00:02.0", ids="8086:4692"
)
NVIDIA_CARD = graphics.GpuDevice(
    name="NVIDIA GeForce RTX 3060", kind="discrete", pci="0000:01:00.0", ids="10de:2504"
)


def _settings(key: str) -> dict[str, str]:
    return {"gpu": key}


def test_automatic_adds_no_variables() -> None:
    assert graphics.launch_env(_settings(""), env={}, devices=(MESA_CARD,)) == {}
    assert graphics.launch_env({}, env={}, devices=(MESA_CARD,)) == {}


def test_choosing_a_mesa_card_sets_dri_prime_and_the_vulkan_device() -> None:
    assert graphics.launch_env(_settings(MESA_CARD.key), env={}, devices=(MESA_CARD,)) == {
        "DRI_PRIME": "pci-0000_03_00_0",
        "MESA_VK_DEVICE_SELECT": "1002:744c",
    }


def test_choosing_an_intel_card_uses_the_same_mesa_variables() -> None:
    assert graphics.launch_env(_settings(INTEL_CARD.key), env={}, devices=(INTEL_CARD,)) == {
        "DRI_PRIME": "pci-0000_00_02_0",
        "MESA_VK_DEVICE_SELECT": "8086:4692",
    }


def test_choosing_an_nvidia_card_uses_the_prime_offload_variables() -> None:
    assert graphics.launch_env(_settings(NVIDIA_CARD.key), env={}, devices=(NVIDIA_CARD,)) == {
        "__NV_PRIME_RENDER_OFFLOAD": "1",
        "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
        "__VK_LAYER_NV_optimus": "NVIDIA_only",
    }


@pytest.mark.parametrize(
    "name", ["DRI_PRIME", "MESA_VK_DEVICE_SELECT", "__NV_PRIME_RENDER_OFFLOAD"]
)
def test_a_variable_the_user_set_wins_over_the_setting(name: str) -> None:
    assert graphics.launch_env(
        _settings(NVIDIA_CARD.key), env={name: "mine"}, devices=(NVIDIA_CARD,)
    ) == {}


def test_a_profile_environment_value_wins_over_the_setting(tmp_path: Path, monkeypatch) -> None:
    _two_amd_cards(tmp_path)
    monkeypatch.setattr(
        graphics, "vulkan_info", lambda **_k: graphics.VulkanInfo(available=True, gpus=(AMD, AMD2))
    )
    ctx = SimpleNamespace(
        config=SimpleNamespace(data=_settings("0000:03:00.0|1002:744c")),
        profile={"extra_env": {"DRI_PRIME": "1"}},
    )
    env: dict[str, str] = {}
    graphics.apply_env(env, ctx, report=[].append, root=tmp_path)
    assert env == {}


def test_the_choice_is_found_whatever_the_probe_order() -> None:
    other = graphics.GpuDevice(
        name="Intel UHD Graphics 730", kind="integrated", pci="0000:00:02.0", ids="8086:4692"
    )
    assert graphics.launch_env(
        _settings(MESA_CARD.key), env={}, devices=(other, MESA_CARD)
    ) == {"DRI_PRIME": "pci-0000_03_00_0", "MESA_VK_DEVICE_SELECT": "1002:744c"}


def test_a_saved_card_missing_today_changes_nothing_and_says_so(
    tmp_path: Path, monkeypatch
) -> None:
    _two_amd_cards(tmp_path)
    monkeypatch.setattr(
        graphics, "vulkan_info", lambda **_k: graphics.VulkanInfo(available=True, gpus=(AMD, AMD2))
    )
    ctx = SimpleNamespace(config=SimpleNamespace(data=_settings("0000:09:00.0|10de:2504")))
    env: dict[str, str] = {}
    lines: list[str] = []
    graphics.apply_env(env, ctx, report=lines.append, root=tmp_path)
    assert env == {}
    assert lines == ["gpu: the chosen graphics card is not present, using Automatic"]


def test_apply_env_adds_the_chosen_card(tmp_path: Path) -> None:
    _two_amd_cards(tmp_path)
    info = graphics.VulkanInfo(available=True, gpus=(AMD, AMD2))
    ctx = SimpleNamespace(config=SimpleNamespace(data=_settings("0000:04:00.0|1002:747e")))
    env: dict[str, str] = {}
    lines: list[str] = []
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(graphics, "vulkan_info", lambda **_k: info)
        graphics.apply_env(env, ctx, report=lines.append, root=tmp_path)
    assert env == {"DRI_PRIME": "pci-0000_04_00_0", "MESA_VK_DEVICE_SELECT": "1002:747e"}
    assert lines == []


# ---- the launch -------------------------------------------------------------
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


@pytest.fixture
def quiet_launch(monkeypatch):
    from nadare.backends import winegame as wg

    monkeypatch.setattr(
        wg.WineGameBackend, "_ensure_default_runner", lambda self, strict=False: None
    )
    monkeypatch.setattr(
        graphics, "vulkan_info", lambda **_k: graphics.VulkanInfo(available=False)
    )


def test_a_game_launch_gets_the_chosen_card(tmp_path: Path, quiet_launch, monkeypatch) -> None:
    from nadare.backends import winegame as wg

    seen: dict[str, str] = {}

    def fake_stream(_argv, env, **_kw):
        seen.update(env)
        return 0

    patch_everywhere(monkeypatch, wg, "stream", fake_stream)
    monkeypatch.setattr(graphics, "enumerate_gpus", lambda **_k: (MESA_CARD,))
    backend, _events = _backend(tmp_path)
    backend.ctx.config.data["gpu"] = MESA_CARD.key
    backend.launch()
    assert seen["DRI_PRIME"] == "pci-0000_03_00_0"
    assert seen["MESA_VK_DEVICE_SELECT"] == "1002:744c"


def test_a_game_launch_logs_a_missing_saved_card(tmp_path: Path, quiet_launch, monkeypatch) -> None:
    from nadare.backends import winegame as wg

    patch_everywhere(monkeypatch, wg, "stream", lambda *_a, **_k: 0)
    monkeypatch.setattr(graphics, "enumerate_gpus", lambda **_k: (MESA_CARD,))
    backend, events = _backend(tmp_path)
    backend.ctx.config.data["gpu"] = "0000:09:00.0|10de:2504"
    backend.launch()
    lines = [m for m in _messages(events) if m.startswith("gpu: ")]
    assert lines == ["gpu: the chosen graphics card is not present, using Automatic"]
