# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Weak-GPU compatibility: renderer choice, Vulkan probe and renderer detection.

DXVK/VKD3D 2.x need Vulkan 1.3. On old/weak GPUs that only expose Vulkan 1.0
or no Vulkan at all, a DXVK game shows a black screen or crashes. The escape
hatch is Wine's OpenGL-based Direct3D (WineD3D): Proton turns it on with
``PROTON_USE_WINED3D=1``, bare Wine with builtin ``d3d9/d3d10core/d3d11/dxgi``
DLL overrides.

Everything that touches those choices lives here so the Wine/Proton backends
share one implementation: the ``renderer`` profile option, the Vulkan capability
probe, the launch-environment mapping and the after-launch diagnostic that
reads ``/proc/<pid>/maps`` to see which renderer a running game actually uses.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import mangohud, process, vkprobe
from .config import profile_value

#: Renderer profile values, in Settings order.
RENDERER_CHOICES: tuple[tuple[str, str], ...] = (
    ("Auto (Vulkan if available)", "auto"),
    ("Vulkan (DXVK)", "vulkan"),
    ("OpenGL (WineD3D, GPUs without Vulkan)", "opengl"),
)

RENDERER_HELP = (
    "Graphics backend. Auto uses Vulkan (DXVK) on every GPU that has Vulkan, and "
    "OpenGL (WineD3D) only on a GPU without Vulkan, where it is slower but works."
)

#: DLLs DXVK/VKD3D replace and the Wine builtin override that forces WineD3D.
_WINED3D_OVERRIDE = "d3d9,d3d10core,d3d11,dxgi=b"

#: Vulkan version DXVK/VKD3D 2.x require to work at all.
_MIN_DXVK_VERSION = (1, 3)

#: A runner family is stale when upstream has not released for this long.
STALE_DAYS = 90


@dataclass(frozen=True)
class VulkanGpu:
    """One physical GPU the Vulkan probe found, with its PCI IDs when the probe gives them."""

    name: str
    kind: str = "other"
    #: PCI vendor and device IDs as four hex digits without ``0x`` (``"1002"``).
    vendor: str = ""
    device: str = ""


@dataclass(frozen=True)
class GpuDevice:
    """One GPU the settings picker offers.

    ``key`` names it by the PCI address and the PCI IDs, never by its position in
    the probe's list, so a saved choice survives a probe that orders cards
    differently or a card that moves to another slot.
    """

    name: str
    kind: str
    pci: str
    ids: str
    driver: str = ""

    @property
    def key(self) -> str:
        return f"{self.pci}|{self.ids}"


@dataclass(frozen=True)
class VulkanInfo:
    """Result of the machine's Vulkan capability probe."""

    available: bool
    api_version: str | None = None
    device: str | None = None
    driver: str | None = None
    #: ``api_version`` is the loader's instance version, not a device's (no
    #: ``vulkaninfo``): a hardware ICD is present, but no GPU was enumerated.
    loader_only: bool = False
    #: Every physical GPU the probe found, in probe order (no CPU rasteriser).
    #: ``device`` is the one the renderer decision picked; on a hybrid laptop
    #: that is not necessarily the one the game opens (#1984).
    devices: tuple[str, ...] = ()
    #: The same GPUs with the vendor/device IDs the picker joins to sysfs (#1947).
    gpus: tuple[VulkanGpu, ...] = ()


# ---------------------------------------------------------------------------
# Vulkan probe
# ---------------------------------------------------------------------------
_INFO_CACHE: dict[str, VulkanInfo] = {}
_INFO_LOCK = threading.Lock()


def _normalize_version(raw: Any) -> str | None:
    """Return ``major.minor.patch`` from a textual or numeric Vulkan version."""
    if raw in (None, ""):
        return None
    text = str(raw).strip().split()[0]
    value: int | None = None
    if re.fullmatch(r"\d+", text):
        value = int(text)
    elif re.fullmatch(r"0[xX][0-9a-fA-F]+", text):  # older vulkaninfo prints hex
        value = int(text, 16)
    if value is not None:
        return f"{value >> 22}.{(value >> 12) & 0x3FF}.{value & 0xFFF}"
    return text


_DEVICE_RE = re.compile(r"^\s*GPU\d+\s*:\s*$", re.IGNORECASE)
_FIELD_RE = re.compile(r"^\s*([A-Za-z]+)\s*=\s*(.+?)\s*$")
_INSTANCE_RE = re.compile(r"Vulkan Instance Version:\s*(\S+)")


def _devices(text: str) -> list[dict[str, str]]:
    devices: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in text.splitlines():
        if _DEVICE_RE.match(line):
            if current is not None:
                devices.append(current)
            current = {}
            continue
        if current is None:
            continue
        match = _FIELD_RE.match(line)
        if match:
            current[match.group(1).lower()] = match.group(2).strip()
    if current is not None:
        devices.append(current)
    return devices


def _device_rank(device: Mapping[str, str], instance_version: str | None) -> tuple:
    """Sort key: highest API version first, discrete GPU on a tie."""
    version = _normalize_version(device.get("apiversion")) or instance_version
    numbers = tuple(int(part) for part in re.findall(r"\d+", version or ""))
    discrete = device.get("devicetype", "").upper().endswith(
        "PHYSICAL_DEVICE_TYPE_DISCRETE_GPU"
    )
    return (numbers, discrete)


def _device_kind(value: str) -> str:
    """``discrete``/``integrated`` from a Vulkan ``deviceType`` name, else ``other``."""
    upper = value.upper()
    if upper.endswith("DISCRETE_GPU"):
        return "discrete"
    if upper.endswith("INTEGRATED_GPU"):
        return "integrated"
    return "other"


def _hex_id(value: Any) -> str:
    """A Vulkan vendor/device ID as four lower-case hex digits (``"1002"``)."""
    if isinstance(value, int):
        return f"{value:04x}"
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    try:
        return f"{int(text, 16):04x}" if text else ""
    except ValueError:
        return ""


def parse_vulkan_summary(text: str) -> VulkanInfo:
    """Parse ``vulkaninfo --summary`` into a :class:`VulkanInfo`.

    Only physical devices are considered. The device with the highest API version
    wins, with a discrete GPU preferred on a tie (a hybrid laptop's 1.2 iGPU must
    not hide a 1.3 dGPU and force OpenGL/DXVK-off). The instance version is used
    when every device block omits ``apiVersion``.
    """
    instance_match = _INSTANCE_RE.search(text)
    instance_version = _normalize_version(instance_match.group(1)) if instance_match else None
    best: Mapping[str, str] | None = None
    best_rank: tuple | None = None
    names: list[str] = []
    gpus: list[VulkanGpu] = []
    for device in _devices(text):
        kind = device.get("devicetype", "").upper()
        if kind.endswith("PHYSICAL_DEVICE_TYPE_CPU"):
            continue
        name = device.get("devicename") or ""
        if name and name not in names:
            names.append(name)
        gpus.append(
            VulkanGpu(
                name=name,
                kind=_device_kind(kind),
                vendor=_hex_id(device.get("vendorid")),
                device=_hex_id(device.get("deviceid")),
            )
        )
        rank = _device_rank(device, instance_version)
        if best_rank is None or rank > best_rank:
            best, best_rank = device, rank
    if best is None:
        return VulkanInfo(available=False)
    return VulkanInfo(
        available=True,
        api_version=_normalize_version(best.get("apiversion")) or instance_version,
        device=best.get("devicename") or None,
        driver=best.get("drivername") or None,
        devices=tuple(names),
        gpus=tuple(gpus),
    )


def _instance_version() -> VulkanInfo:
    """Probe ``libvulkan.so.1`` directly when ``vulkaninfo`` is absent."""
    try:
        lib = ctypes.CDLL("libvulkan.so.1")
    except OSError:
        return VulkanInfo(available=False)
    try:
        fn = lib.vkEnumerateInstanceVersion
    except AttributeError:
        return VulkanInfo(available=False)
    version = ctypes.c_uint32()
    fn.argtypes = [ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int
    try:
        if fn(ctypes.byref(version)) != 0:  # VK_SUCCESS
            return VulkanInfo(available=False)
    except OSError:
        return VulkanInfo(available=False)
    return VulkanInfo(available=True, api_version=_normalize_version(version.value))


def vulkan_info(*, refresh: bool = False) -> VulkanInfo:
    """Return (and cache) the machine's Vulkan capability.

    Prefers ``vulkaninfo --summary`` (device + driver names); falls back to
    loading ``libvulkan.so.1``; returns ``available=False`` when neither works.
    Cached for the life of the process because it shells out.  The cache is
    guarded so concurrent UI/doctor callers probe exactly once.
    """
    with _INFO_LOCK:
        if not refresh and "info" in _INFO_CACHE:
            return _INFO_CACHE["info"]
        info = _query_vulkan()
        _INFO_CACHE["info"] = info
        return info


#: Trusted directories searched for ``vulkaninfo`` (L10). The process ``PATH``
#: is deliberately not consulted, so a dropped ``vulkaninfo`` earlier on an
#: attacker-influenced ``PATH``/cwd cannot be executed. The last entry is the
#: NixOS system profile, which has no /usr/bin (#2262).
_VULKANINFO_PATH = (
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/run/current-system/sw/bin"
)
_NIX_STORE = "/nix/store/"


def _user_name() -> str:
    import pwd

    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return ""


def _vulkaninfo_search_path(environ: Mapping[str, str] | None = None) -> str:
    """The trusted directories plus the NixOS places a package can put ``vulkaninfo`` (#2262).

    NixOS installs per-user packages under ``/etc/profiles/per-user/NAME/bin``, and a Nix
    package wrapper puts its tools on ``PATH`` from ``/nix/store``. Both are root-owned and
    read-only, so they are as safe as /usr/bin; every other ``PATH`` entry stays ignored.
    """
    dirs = _VULKANINFO_PATH.split(os.pathsep)
    name = _user_name()
    if name:
        dirs.append(f"/etc/profiles/per-user/{name}/bin")
    env = os.environ if environ is None else environ
    for entry in env.get("PATH", "").split(os.pathsep):
        if (
            entry.startswith(_NIX_STORE)
            and len(entry) > len(_NIX_STORE)
            and os.path.normpath(entry) == entry.rstrip("/")
            and entry not in dirs
        ):
            dirs.append(entry)
    return os.pathsep.join(dirs)


def _vulkaninfo_path() -> str | None:
    return shutil.which("vulkaninfo", path=_vulkaninfo_search_path())


#: Directories holding Vulkan ICD manifests (one JSON per installed driver). NixOS links the
#: drivers of the running system under /run/opengl-driver (and -32 for 32-bit) (#2262).
_ICD_DIRS = (
    "/usr/share/vulkan/icd.d",
    "/usr/local/share/vulkan/icd.d",
    "/etc/vulkan/icd.d",
    "/run/opengl-driver/share/vulkan/icd.d",
    "/run/opengl-driver-32/share/vulkan/icd.d",
)
#: ICD manifests that are CPU rasterisers, not a GPU.
_SOFTWARE_ICD_MARKERS = ("lvp", "lavapipe", "swrast", "llvmpipe", "cpu")


def _hardware_icd_present(dirs: tuple[str, ...] | None = None) -> bool:
    """True when some installed Vulkan ICD manifest is not a software rasteriser."""
    import os

    from . import sandbox

    flatpak = sandbox.in_flatpak()
    for directory in dirs if dirs is not None else _ICD_DIRS:
        if flatpak and "/opengl-driver-32/" in str(directory):
            continue
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            lowered = name.lower()
            if flatpak and any(arch in lowered for arch in ("i386", "i686", "x86.json")):
                continue
            if not lowered.endswith(".json"):
                continue
            if any(marker in lowered for marker in _SOFTWARE_ICD_MARKERS):
                continue
            return True
    return False


def implicit_layer_summary(env: Mapping[str, str]) -> str:
    """Estimate enabled layers from manifest switches without opening their libraries."""
    override = env.get("VK_IMPLICIT_LAYER_PATH")
    paths = override or env.get("VK_ADD_IMPLICIT_LAYER_PATH", "")
    roots = [Path(p) for p in paths.split(":") if p.startswith("/")]
    if not override:
        roots.extend(mangohud.default_layer_roots(env))
        for base in env.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":"):
            if base.startswith("/"):
                roots.append(Path(base) / "vulkan/implicit_layer.d")
    found = []
    disabled = env.get("VK_LOADER_LAYERS_DISABLE", "").split(",")
    if {"~all~", "~implicit~"}.intersection(disabled):
        return "Vulkan implicit layers disabled by VK_LOADER_LAYERS_DISABLE"
    for folder in dict.fromkeys(roots):
        try:
            files = sorted(folder.glob("*.json"))
        except (OSError, ValueError):
            continue
        for path in files:
            try:
                if not path.is_file() or path.stat().st_size > 1024 * 1024:
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(data, dict):
                continue
            layers = data.get("layers", [data.get("layer")])
            for layer in layers if isinstance(layers, list) else []:
                if not isinstance(layer, dict):
                    continue
                name = layer.get("name")
                on = layer.get("enable_environment", {})
                off = layer.get("disable_environment", {})
                if not isinstance(name, str) or not name.isprintable() or name in disabled:
                    continue
                if not isinstance(on, dict) or not isinstance(off, dict):
                    continue
                if any(env.get(k) != v for k, v in on.items()) or any(k in env for k in off):
                    continue
                if str(path).isprintable():
                    found.append(f"{name} ({path})")
    return "Vulkan implicit layers (manifests): " + (", ".join(found) or "none detected")


def _query_vulkan() -> VulkanInfo:
    exe = _vulkaninfo_path()
    if exe:
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                [exe, "--summary"],
                env={**process.child_environ(), "VK_LOADER_LAYERS_DISABLE": "~implicit~"},
                capture_output=True,
                text=True,
                errors="replace",
                timeout=20,
                check=False,
            )
            text = (proc.stdout or "") + "\n" + (proc.stderr or "")
            info = parse_vulkan_summary(text)
            if info.available:
                return info
            if "deviceType" in text:  # devices listed, all CPU/software
                return VulkanInfo(available=False, driver="software")
            if proc.returncode != 0 and "no drivers" in text.lower():
                return VulkanInfo(available=False)  # a loader alone is not a GPU
            # Any other failure (it segfaults when it cannot reach the X server) says
            # nothing about the GPU: ask the driver probe below instead.
        except (OSError, subprocess.SubprocessError):
            pass
    # No usable vulkaninfo (the Flatpak never has it, most distros do not install it): ask the
    # driver itself in a helper process, the way vulkaninfo does.
    probed = _run_vkprobe()
    if probed is not None:
        from_probe = _info_from_probe(probed)
        if from_probe is not None:
            return from_probe
    # No answer either. The loader's instance version alone says nothing about
    # a device, but an installed *hardware* ICD does: ``vulkan-tools`` is not
    # installed by default on most distros, so a missing vulkaninfo must not demote
    # a machine with a real GPU driver to WineD3D.
    if _hardware_icd_present():
        loader = _instance_version()
        if loader.available:
            return VulkanInfo(
                available=True, api_version=loader.api_version, loader_only=True
            )
    return VulkanInfo(available=False)


#: Seconds the driver probe may take (a first Vulkan instance can compile shader caches).
_VKPROBE_TIMEOUT = 20


def _run_vkprobe() -> dict | None:
    """``nadare _vkprobe`` in its own process: its JSON answer, or ``None`` on any failure."""
    try:
        proc = subprocess.run(  # noqa: S603 - our own executable, fixed argv
            vkprobe.command(),
            env={**process.child_environ(), "VK_LOADER_LAYERS_DISABLE": "~implicit~"},
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_VKPROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("devices"), list) else None


def _info_from_probe(data: Mapping[str, Any]) -> VulkanInfo | None:
    """The best GPU the probe found; ``None`` when it found no device at all."""
    devices = [d for d in data.get("devices", []) if isinstance(d, Mapping)]
    if not devices:
        return None
    gpus = [d for d in devices if d.get("type") != "cpu"]
    if not gpus:
        return VulkanInfo(available=False, driver="software")

    def rank(device: Mapping[str, Any]) -> tuple:
        numbers = tuple(int(part) for part in re.findall(r"\d+", str(device.get("api") or "")))
        return (numbers, device.get("type") == "discrete")

    best = max(gpus, key=rank)
    names: list[str] = []
    found: list[VulkanGpu] = []
    for device in gpus:
        name = str(device.get("name") or "")
        if name and name not in names:
            names.append(name)
        kind = str(device.get("type") or "other")
        found.append(
            VulkanGpu(
                name=name,
                kind=kind if kind in ("discrete", "integrated") else "other",
                vendor=_hex_id(device.get("vendor")),
                device=_hex_id(device.get("device")),
            )
        )
    return VulkanInfo(
        available=True,
        api_version=_normalize_version(best.get("api")),
        device=str(best.get("name") or "") or None,
        devices=tuple(names),
        gpus=tuple(found),
    )


def has_display(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when an X11 or Wayland display is configured (#437).

    Windows installers such as WebView2 need one; with neither variable set
    (a headless ssh or tty session) they hang instead of failing.
    """
    env = os.environ if environ is None else environ
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def reset_cache() -> None:
    """Drop the cached Vulkan probe (tests, or a GPU hotplug)."""
    with _INFO_LOCK:
        _INFO_CACHE.clear()


def dxvk_ok() -> bool:
    """True when Vulkan is present and new enough for DXVK/VKD3D 2.x."""
    info = vulkan_info()
    if not info.available or not info.api_version:
        return False
    parts = _normalize_version(info.api_version)
    if not parts:
        return False
    nums = tuple(int(p) for p in re.findall(r"\d+", parts)[:3])
    return nums[:2] >= _MIN_DXVK_VERSION


_LOADER_ONLY_NOTE = (
    "Vulkan version could not be read from the driver (vulkan-tools is missing); "
    "DXVK was assumed to work. If the game shows a black screen, install vulkan-tools "
    "or update your graphics driver."
)


#: Variables that ask the Vulkan stack for a specific adapter. ``DRI_PRIME`` is
#: deliberately not here: it only moves OpenGL/EGL, never the Vulkan device a
#: Proton game uses (#1984).
_DEVICE_PICK_VARS = ("DXVK_FILTER_DEVICE_NAME", "MESA_VK_DEVICE_SELECT")


def gpu_available_text(info: VulkanInfo, environ: Mapping[str, str] | None = None) -> str:
    """What the probe knows about this machine's GPUs, for the launch log (#1984).

    Names every GPU the probe found. With more than one, the driver picks unless
    the launch environment asks for a device, and the line says so instead of
    naming one adapter as if the game used it.
    """
    if not info.available:
        return "Vulkan unavailable"
    names = [
        name
        for name in (info.devices or ((info.device,) if info.device else ()))
        if name
    ]
    names = list(dict.fromkeys(names))
    if not names:
        version = f" {info.api_version}" if info.api_version else ""
        return f"Vulkan available{version}"
    details = [f"Vulkan {info.api_version}"] if info.api_version else []
    if len(names) == 1 and info.driver:
        details.insert(0, info.driver)
    text = "; ".join(names)
    if details:
        text += f" ({', '.join(details)})"
    if len(names) > 1:
        env = environ or {}
        asked = next((key for key in _DEVICE_PICK_VARS if env.get(key)), None)
        text += f"; {asked} is set" if asked else "; the driver chooses"
    return text


def vulkan_note() -> str:
    """One-line warning for game status when DXVK cannot work, or was only assumed."""
    if dxvk_ok():
        return _LOADER_ONLY_NOTE if vulkan_info().loader_only else ""
    info = vulkan_info()
    if not info.available:
        return (
            "No Vulkan GPU was found, so games run on OpenGL (WineD3D), which is slower. "
            "Install or update your GPU's Vulkan driver."
        )
    # A GPU that has Vulkan stays on Vulkan: the fix is
    # the driver, never OpenGL.
    found = f"Vulkan {info.api_version}" if info.api_version else "an unknown Vulkan version"
    return (
        f"Your graphics driver reports {found}; Vulkan games need 1.3. "
        "If the game will not start, update your graphics driver."
    )


# ---------------------------------------------------------------------------
# GPU choice -> launch environment (#1947)
# ---------------------------------------------------------------------------
#: The DRM cards in sysfs; the PCI address behind a render node lives here.
DRM_ROOT = Path("/sys/class/drm")
_CARD_RE = re.compile(r"^card\d+$")

#: Every variable a chosen GPU may set. A value the user already has wins, so
#: the whole choice is skipped instead of changing a device under their feet.
GPU_ENV_VARS = (
    "DRI_PRIME",
    "MESA_VK_DEVICE_SELECT",
    "__NV_PRIME_RENDER_OFFLOAD",
    "__GLX_VENDOR_LIBRARY_NAME",
    "__VK_LAYER_NV_optimus",
)


def _uevent(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def _drm_cards(root: Path | None = None) -> list[tuple[str, str, str]]:
    """``(pci address, vendor:device, driver)`` per card in sysfs, in card order."""
    root = DRM_ROOT if root is None else Path(root)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    cards: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for entry in entries:
        if not _CARD_RE.match(entry.name):
            continue
        data = _uevent(entry / "device" / "uevent")
        pci = str(data.get("PCI_SLOT_NAME") or "").strip().lower()
        ids = str(data.get("PCI_ID") or "").strip().lower()
        if not pci or not ids or pci in seen:
            continue
        seen.add(pci)
        cards.append((pci, ids, str(data.get("DRIVER") or "").strip()))
    return cards


def enumerate_gpus(
    *, info: VulkanInfo | None = None, root: Path | None = None
) -> tuple[GpuDevice, ...]:
    """Every card the picker offers, with the probe's name and kind (#1947).

    The probe runs once, in :func:`vulkan_info`; its names and types are joined
    to the cards in ``/sys/class/drm`` by PCI ID, so no second probe is needed.
    A card the probe did not name is still listed by its IDs, so the environment
    can be set for it.
    """
    info = vulkan_info() if info is None else info
    probes = list(info.gpus)
    found: list[GpuDevice] = []
    for pci, ids, driver in _drm_cards(root):
        match = next(
            (g for g in probes if g.vendor and g.device and f"{g.vendor}:{g.device}" == ids),
            None,
        )
        if match is None:
            # An older probe answer carries no device ID: a vendor-only match is
            # safe only when it can name exactly one card.
            same = [g for g in probes if g.vendor and ids.startswith(f"{g.vendor}:")]
            match = same[0] if len(same) == 1 else None
        found.append(
            GpuDevice(
                name=match.name if match and match.name else ids,
                kind=match.kind if match else "other",
                pci=pci,
                ids=ids,
                driver=driver,
            )
        )
    return tuple(found)


def gpu_env(device: GpuDevice) -> dict[str, str]:
    """The variables that send a game to ``device``.

    Mesa (AMD/Intel) takes the PCI address and the Vulkan device. NVIDIA takes
    the PRIME render-offload variables instead: its Vulkan driver ignores
    ``MESA_VK_DEVICE_SELECT``.
    """
    vendor = device.ids.split(":", 1)[0]
    if vendor == "10de":
        return {
            "__NV_PRIME_RENDER_OFFLOAD": "1",
            "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
            "__VK_LAYER_NV_optimus": "NVIDIA_only",
        }
    return {
        "DRI_PRIME": "pci-" + device.pci.replace(":", "_").replace(".", "_"),
        "MESA_VK_DEVICE_SELECT": device.ids,
    }


def launch_env(
    settings: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
    *,
    devices: Iterable[GpuDevice] | None = None,
) -> dict[str, str]:
    """Variables for the saved GPU; ``{}`` for Automatic, a missing card or a user choice.

    Automatic adds nothing, so the game runs with exactly the environment it had
    before this setting existed. A card that is no longer present also adds
    nothing: the caller reports the fallback in the launch log.
    """
    key = str(settings.get("gpu") or "").strip()
    if not key:
        return {}
    current = env or {}
    if any(current.get(name) for name in GPU_ENV_VARS):
        return {}
    chosen = next(
        (d for d in (devices if devices is not None else enumerate_gpus()) if d.key == key),
        None,
    )
    return gpu_env(chosen) if chosen is not None else {}


def apply_env(
    env: dict[str, str],
    ctx: Any,
    *,
    report: Callable[[str], None] | None = None,
    root: Path | None = None,
) -> None:
    """Add the global GPU choice to a game's ``env`` and say when it is gone.

    ``report`` writes the one fallback line to the launch log. A profile
    ``Environment`` line is merged after this, and a host variable is already in
    ``env``, so either always wins.
    """
    settings = getattr(getattr(ctx, "config", None), "data", None) or {}
    key = str(settings.get("gpu") or "").strip()
    if not key:
        return
    if any(env.get(name) for name in GPU_ENV_VARS):
        return
    profile_env = profile_value(getattr(ctx, "profile", None) or {}, "extra_env")
    if isinstance(profile_env, Mapping) and any(
        str(profile_env.get(name) or "") for name in GPU_ENV_VARS
    ):
        return
    chosen = next((d for d in enumerate_gpus(root=root) if d.key == key), None)
    if chosen is None:
        if report is not None:
            report("gpu: the chosen graphics card is not present, using Automatic")
        return
    env.update(gpu_env(chosen))


# ---------------------------------------------------------------------------
# renderer choice -> launch environment
# ---------------------------------------------------------------------------
def renderer_choice(profile: Mapping[str, Any] | None) -> str:
    """The profile's renderer setting, clamped to a known value."""
    if not profile:
        return "auto"
    value = str(profile.get("renderer") or "auto").strip().lower()
    return value if value in ("auto", "vulkan", "opengl") else "auto"


def effective_renderer(profile: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """Resolve ``auto`` to ``vulkan``/``opengl`` and explain a fallback.

    ``auto`` keeps every GPU that has Vulkan on Vulkan, whatever its version;
    OpenGL only when there is no Vulkan GPU at all.
    Returns ``(renderer, note)`` where the note is non-``None`` when ``auto`` fell
    back to OpenGL, or picked Vulkan on an old or only assumed version (#781).
    """
    choice = renderer_choice(profile)
    if choice == "auto":
        if vulkan_info().available:
            return "vulkan", vulkan_note() or None
        return "opengl", "No Vulkan GPU found; using OpenGL (WineD3D) for this launch"
    return choice, None


def _merge_overrides(existing: str, wanted: str) -> str:
    """Append ``wanted`` DLL overrides without discarding the user's own."""
    parts = [p.strip() for p in existing.split(";") if p.strip()]
    parts.append(wanted)
    return ";".join(parts)


def renderer_env(
    profile: Mapping[str, Any] | None,
    *,
    kind: str,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Environment additions that select the profile's renderer.

    ``kind`` is ``"proton"`` for umu/Proton launches and ``"wine"`` for bare
    Wine. Vulkan adds nothing (DXVK is the default); OpenGL sets
    ``PROTON_USE_WINED3D=1`` for Proton or builtin Direct3D DLL overrides for
    Wine. Callers merge the result into the child environment.
    """
    renderer, _note = effective_renderer(profile)
    if renderer == "vulkan":
        return {}
    if kind == "proton":
        return {"PROTON_USE_WINED3D": "1"}
    existing = ""
    if environ is not None:
        existing = str(environ.get("WINEDLLOVERRIDES") or "")
    return {"WINEDLLOVERRIDES": _merge_overrides(existing, _WINED3D_OVERRIDE)}


# ---------------------------------------------------------------------------
# after-launch renderer diagnostic (/proc/<pid>/maps)
# ---------------------------------------------------------------------------
#: D3D modules that a DXVK/Direct3D11-or-9 game maps. ``d3d12.dll``/``d3d12core.dll``
#: are deliberately separate: a game can ship its own Agility SDK ``D3D12Core.dll`` in
#: its install folder and map it without rendering through VKD3D-Proton.
_D3D_DLL_RE = re.compile(r"/(?:d3d11|dxgi|d3d10core|d3d10|d3d9|d3d8)\.dll")
#: An actual OpenGL client library (not just ``libGLX_nvidia``, which is also a Vulkan ICD).
_OPENGL_LIB_RE = re.compile(r"/lib(?:gl|egl|glx)\.so")


def _trusted_d3d12_module(line: str) -> bool:
    """Whether a maps line names a Wine/Proton/VKD3D D3D12 module, not a game's own copy."""
    if any(
        marker in line
        for marker in (
            "/system32/",
            "/syswow64/",
            "/vkd3d-proton/",
            "/vkd3d-low-latency/",
            "/lib/wine/",
        )
    ):
        return True
    # A bare fragment such as ``...d3d12core.dll...`` has no game-folder path to judge.
    return "/" not in line


def classify_maps(text: str) -> str:
    """Classify one ``/proc/<pid>/maps`` blob into a renderer label."""
    low = text.lower()
    trusted_core = False
    foreign_core = False
    trusted_d3d12_loader = False
    for line in low.splitlines():
        if "d3d12core.dll" in line:
            if _trusted_d3d12_module(line):
                trusted_core = True
            else:
                foreign_core = True
        elif "d3d12.dll" in line:
            if _trusted_d3d12_module(line):
                trusted_d3d12_loader = True
    # Only VKD3D-Proton's own d3d12core (or a runner path) means it is rendering D3D12.
    # Wine's own ``libvkd3d-shader``/``libvkd3d-utils`` are mapped into most game
    # processes (HLSL compilation) and say nothing about the renderer. A game-local
    # ``D3D12Core.dll`` (Agility SDK) is not VKD3D-Proton, and a bare ``d3d12.dll``
    # loader with another API in the process can just be a capability probe.
    if "vkd3d-proton" in low or "vkd3d-low-latency" in low or trusted_core:
        return "VKD3D on Vulkan"
    if trusted_d3d12_loader and not foreign_core:
        has_d3d_client = bool(
            re.search(r"/(?:d3d11|d3d10core|d3d10|d3d9|d3d8)\.dll", low)
        )
        other_api = (
            "libvulkan" in low
            or "winevulkan" in low
            or "vulkan-1" in low
            or "wined3d" in low
            or "libgl" in low
            or "libegl" in low
            or "libglx" in low
        )
        if not has_d3d_client:
            # A bare D3D12 loader alongside Vulkan/OpenGL (even with DXVK's shared
            # dxgi.dll) is a probe or a failed D3D12 init, not proof VKD3D rendered.
            return "unknown" if other_api else "VKD3D on Vulkan"
        # With D3D11/D3D9 also mapped and no VKD3D-Proton core, let the D3D11/9
        # renderer checks below decide; the D3D12 loader alone is not evidence.
    if "dxvk" in low:
        return "DXVK on Vulkan"
    # Proton often copies DXVK into the prefix as plain system32/d3d11.dll etc.,
    # so no "dxvk" in the path. A D3D dll plus the Vulkan loader is DXVK.
    # (libGLX_* is also NVIDIA's Vulkan ICD, so the GL check comes last.)
    has_d3d = bool(_D3D_DLL_RE.search(low))
    vulkan = "libvulkan" in low or "winevulkan" in low or "vulkan-1" in low
    opengl = bool(_OPENGL_LIB_RE.search(low))
    if "wined3d" in low and (not has_d3d or "libvulkan" in low or opengl):
        return "WineD3D on OpenGL"
    if has_d3d and vulkan:
        return "DXVK on Vulkan"
    if has_d3d and "wined3d" in low:
        # D3D dlls and wined3d mapped but nothing has opened Vulkan yet: the
        # game is still starting (launcher/shield stage). Don't guess.
        return "unknown"
    if "libgl" in low or "libegl" in low or "libglx" in low:
        return "OpenGL"
    if vulkan:
        return "Vulkan"
    return "unknown"


def read_maps(pid: int, *, proc_root: str | Path = "/proc") -> str:
    try:
        return (Path(proc_root) / str(pid) / "maps").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


#: A DRM render node in a ``/proc/<pid>/fd`` link (``/dev/dri/renderD128``).
_RENDER_NODE_RE = re.compile(r"/dri/(renderD\d+)$")
#: A PCI address in a DRM ``uevent`` file (``PCI_ID=1002:731F``).
_PCI_ID_RE = re.compile(r"([0-9a-fA-F]{4}:[0-9a-fA-F]{4})")


def opened_render_nodes(pid: int, *, proc_root: str | Path = "/proc") -> list[str]:
    """The DRM render nodes process ``pid`` has open (``renderD128``, ...)."""
    try:
        entries = list((Path(proc_root) / str(pid) / "fd").iterdir())
    except OSError:
        return []
    nodes: list[str] = []
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        match = _RENDER_NODE_RE.search(target)
        if match and match.group(1) not in nodes:
            nodes.append(match.group(1))
    return nodes


def render_node_pci_id(
    node: str, *, sys_root: str | Path = "/sys/class/drm"
) -> str | None:
    """The PCI address (``vendor:device``) behind a render node, from its ``uevent``."""
    try:
        text = (Path(sys_root) / node / "device" / "uevent").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("PCI_ID="):
            match = _PCI_ID_RE.fullmatch(line.partition("=")[2].strip())
            return match.group(1).lower() if match else None
    return None


def opened_gpu_id(
    pids: Iterable[int],
    *,
    proc_root: str | Path = "/proc",
    sys_root: str | Path = "/sys/class/drm",
) -> str | None:
    """The adapter a running game actually opened, as ``vendor:device`` (#1984).

    Reads the render node from the game process's open files, so it needs no
    game-log parsing. A publisher launcher may sit on the integrated card while
    the game draws on the discrete one, so a process with DXVK/VKD3D mapped is
    tried first. ``None`` when the nodes or their uevents cannot be read (a
    restricted ``/proc`` or a PID namespace); callers then keep the old line.
    """
    pids = list(pids)
    drawing = [
        pid
        for pid in pids
        if classify_maps(read_maps(pid, proc_root=proc_root))
        in ("DXVK on Vulkan", "VKD3D on Vulkan")
    ]
    ordered = drawing + [pid for pid in pids if pid not in drawing]
    for pid in ordered:
        for node in opened_render_nodes(pid, proc_root=proc_root):
            pci_id = render_node_pci_id(node, sys_root=sys_root)
            if pci_id:
                return pci_id
    return None


def renderer_text(label: str, device: str | None = None) -> str:
    """The renderer line: what draws, and which adapter it opened when known."""
    return f"{label}, device {device}" if device else label


#: Preference order when picking the game process's renderer across PIDs (#2284).
_RENDERER_RANK: dict[str, int] = {
    "unknown": 0,
    "OpenGL": 1,
    "Vulkan": 2,
    "WineD3D on OpenGL": 3,
    "DXVK on Vulkan": 4,
    "VKD3D on Vulkan": 5,
}


def detect_renderer(pids: Iterable[int], *, proc_root: str | Path = "/proc") -> str:
    """Classify each PID's maps on its own and return the strongest renderer label (#2284)."""
    best = "unknown"
    best_rank = 0
    for pid in pids:
        label = classify_maps(read_maps(pid, proc_root=proc_root))
        rank = _RENDERER_RANK.get(label, 0)
        if rank > best_rank:
            best, best_rank = label, rank
    return best


class RendererProbe:
    """Record the renderer a running game settles on, off the launch thread.

    A daemon thread waits ``delay`` seconds, then scans the pids returned by
    ``pids`` every ``interval`` seconds until a Direct3D translation layer shows
    up (DXVK/VKD3D/WineD3D), the probe is stopped (the game exited) or
    ``timeout`` seconds have passed, and stores the last label. A single early
    sample is not enough: Arknights sits in its CEF launcher for minutes before
    the game loads D3D, and until then only Proton's own GL/Vulkan libs show. The result is readable
    from :attr:`result` and reported to ``on_result`` once.
    """

    FINAL = frozenset({"DXVK on Vulkan", "VKD3D on Vulkan", "WineD3D on OpenGL"})

    def __init__(
        self,
        pids: Callable[[], Iterable[int]],
        *,
        delay: float = 20.0,
        interval: float = 5.0,
        timeout: float = 600.0,
        on_result: Callable[[str], None] | None = None,
        proc_root: str | Path = "/proc",
    ) -> None:
        self._pids = pids
        self.delay = max(0.0, float(delay))
        self.interval = max(0.01, float(interval))
        self.timeout = max(self.delay, float(timeout))
        self.on_result = on_result
        self.proc_root = proc_root
        self.result: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> RendererProbe:
        self._thread = threading.Thread(target=self._run, name="nadare-renderer-probe", daemon=True)
        self._thread.start()
        return self

    def _sample(self) -> str:
        try:
            pids = list(self._pids())
        except Exception:  # noqa: BLE001 - a probe must never break a launch
            pids = []
        return detect_renderer(pids, proc_root=self.proc_root)

    def _run(self) -> None:
        if self._stop.wait(self.delay):
            return
        waited = self.delay
        label = self._sample()
        while label not in self.FINAL and waited < self.timeout:
            if self._stop.wait(self.interval):
                break
            waited += self.interval
            label = self._sample()
        self.result = label
        # Do not deliver a late result after ``stop()``/join timeout: the owner
        # may already have torn down the UI objects the callback touches.
        if self.on_result is not None and not self._stop.is_set():
            try:
                self.on_result(label)
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def __enter__(self) -> RendererProbe:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()
        self.join(timeout=1.0)


__all__ = [
    "DRM_ROOT",
    "GPU_ENV_VARS",
    "GpuDevice",
    "RENDERER_CHOICES",
    "RENDERER_HELP",
    "STALE_DAYS",
    "VulkanGpu",
    "VulkanInfo",
    "apply_env",
    "classify_maps",
    "detect_renderer",
    "dxvk_ok",
    "effective_renderer",
    "enumerate_gpus",
    "gpu_available_text",
    "gpu_env",
    "opened_gpu_id",
    "opened_render_nodes",
    "parse_vulkan_summary",
    "read_maps",
    "render_node_pci_id",
    "renderer_choice",
    "renderer_env",
    "renderer_text",
    "reset_cache",
    "vulkan_info",
    "vulkan_note",
    "RendererProbe",
]
