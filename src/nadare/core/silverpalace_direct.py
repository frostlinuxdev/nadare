# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Let Play start Silver Palace without first opening the publisher's launcher (#1979).

The game expects a per-launch value that normally only the publisher's launcher provides.
Nadare already unpacks that launcher into the prefix (see
:mod:`nadare.core.silverpalace_launcher`); this module reuses what is in that on-disk copy
to produce the same value at launch time. It ships nothing of its own for this and keeps
nothing afterwards: whatever it reads is used for the one launch and dropped.

The small helper in ``shim_src/sp_handoff.c`` does only the parts that must run Windows-side
(the named mapping, the environment, starting the process). If anything here does not work,
the caller falls back to opening the publisher's launcher, exactly as before.

Nothing here touches the game's anti-cheat, account, entitlement or payment checks.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import process, silverpalace_launcher
from .sources import silverpalace
from .strinova_launcher import version_key

#: The mapping name the launcher uses for its handoff, plus 32 hex digits.
MAPPING_PREFIX = "SilverPalace_"
#: Bytes in the mapping; the sealed ticket is shorter and zero padded.
MAPPING_SIZE = 2048
#: The game's own IPC pipe name prefix inside the ticket (unused by the handoff so far).
PIPE_PREFIX = "\\\\.\\pipe\\SPLauncher_"

#: Per-profile values kept between launches; neither is publisher key material.
DEVICE_FILE = "silverpalace-device-id.txt"
MAC_FILE = "silverpalace-adapter-mac.txt"

#: The Windows helper that creates the mapping and starts the game.
SHIM_NAME = "sp_handoff.exe"
SHIM_SOURCE = Path(__file__).resolve().parent / "shim_src" / "sp_handoff.c"
SHIM_PREBUILT = Path(__file__).resolve().parents[1] / "assets" / SHIM_NAME
#: Pinned digest of the prebuilt helper (``scripts/build_sp_shim.sh`` prints the new one).
SHIM_PREBUILT_SHA256 = "f3cbe59f682c1bf71acfa0ad7a47ca311a0dedaefc56d8d05c118634c6a42b0d"
#: Pinned digest of the source it was built from; a test keeps the pair in step.
SHIM_SOURCE_SHA256 = "ffec65d95a88cbfafe73900e55dba50f86490c076ea3a9ba7b4fcbc6bd477239"

_RUN = re.compile(rb"[\x20-\x7e]+")
_B64 = re.compile(rb"[A-Za-z0-9+/]{32}")
_ENV_ID = re.compile(r"[a-z][a-z0-9_]{4,40}")
#: The launcher's own updater name, the anchor the env string sits before in its string table.
_UPDATER = b"SilverPalaceLauncherGlobal_"
_MAC = re.compile(r"([0-9A-F]{2}:){5}[0-9A-F]{2}")
#: Interfaces that carry a container/tunnel address rather than the machine's own.
_VIRTUAL_IFACE = re.compile(r"^(veth|virbr|docker|br-|tap|tun|wg|zt|tailscale|caddy|cni|flannel)")


class HandoffError(RuntimeError):
    """The launch handoff cannot be recreated from what is on disk."""


@dataclass(frozen=True)
class Constants:
    """The three launcher strings the handoff needs, read from the launcher itself."""

    key: bytes
    iv: bytes
    env: str


def find_launcher_app(prefix: Path) -> Path | None:
    """The publisher's versioned launcher program under the prefix, when it is there.

    ``Launcher.exe`` is only a small shortcut target; the constants live in the app it runs.
    Multiple version folders are allowed (an update leaves the old one behind); the newest
    version wins by number (``1.2.10`` after ``1.2.9``), and a linked or incomplete folder
    is refused.
    """
    try:
        candidates = [
            app
            for app in silverpalace_launcher.launcher_dir(prefix).glob(
                f"*/{silverpalace_launcher.LAUNCHER_APP}"
            )
            if app.is_file() and not app.is_symlink() and not app.parent.is_symlink()
        ]
    except OSError:
        return None
    if not candidates:
        return None
    return max(candidates, key=lambda app: (version_key(app.parent.name) or (), app.parent.name))


def extract_constants(data: bytes) -> Constants:
    """Find ``(key, iv, env)`` in a launcher image, or raise :class:`HandoffError`.

    The key is a 24-byte printable run whose own base64 also appears in the image; the IV is
    the 16-byte run that ends just before it. Requiring exactly one pair is what makes this
    self-validating: a version bump that moves the strings is still found, while a picture
    without them is refused instead of guessed at.
    """
    present = {match.group() for match in _B64.finditer(data)}
    runs = [(match.start(), match.group()) for match in _RUN.finditer(data)]
    keys = [
        (start, text)
        for start, text in runs
        if len(text) == 24 and base64.b64encode(text) in present
    ]
    ivs = [(start, text) for start, text in runs if len(text) == 16]
    pairs = [
        (iv_start, iv, key_start, key)
        for key_start, key in keys
        for iv_start, iv in ivs
        if 0 < key_start - (iv_start + 16) <= 16
    ]
    if len(pairs) != 1:
        raise HandoffError(f"the launcher has {len(pairs)} key/IV pairs, expected one")
    _iv_start, iv, _key_start, key = pairs[0]
    env = _extract_env(runs)
    return Constants(key=key, iv=iv, env=env)


def _extract_env(runs: list[tuple[int, bytes]]) -> str:
    """The release environment string: the run right before the launcher's updater anchor."""
    found: set[str] = set()
    for index, (start, text) in enumerate(runs):
        if not (text.startswith(_UPDATER) and text.endswith(b"UpdateServer")) or index == 0:
            continue
        previous_start, previous = runs[index - 1]
        if start - (previous_start + len(previous)) > 8:
            continue
        name = previous.decode("ascii", "replace")
        if _ENV_ID.fullmatch(name):
            found.add(name)
    if len(found) != 1:
        raise HandoffError(f"the launcher names {len(found)} release environments, expected one")
    return found.pop()


def _cipher(key: bytes, iv: bytes):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    return Cipher(algorithms.AES(key), modes.CBC(iv))


def seal(text: bytes, key: bytes, iv: bytes) -> str:
    """The launcher's base64(AES-CBC(text)) with PKCS#7 padding."""
    pad = 16 - len(text) % 16
    padded = text + bytes([pad]) * pad
    encryptor = _cipher(key, iv).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


def unseal(text: str, key: bytes, iv: bytes) -> bytes:
    """The inverse of :func:`seal` (used by the tests and by ``--selftest`` tooling)."""
    decryptor = _cipher(key, iv).decryptor()
    out = decryptor.update(base64.b64decode(text)) + decryptor.finalize()
    return out[: -out[-1]] if out and 0 < out[-1] <= 16 else out.rstrip(b"\0")


def sign_secret(key: bytes) -> str:
    """The ticket's signature field: the launcher's key, base64 encoded."""
    return base64.b64encode(key).decode("ascii")


def ticket_json(
    *,
    device: str,
    install_dir: str,
    pipe: str,
    mac: str,
    env: str,
    key: bytes,
    now: datetime | None = None,
) -> str:
    """The ticket object the launcher seals into its mapping. Key order is irrelevant."""
    moment = now or datetime.now()
    stamp = moment.strftime("%Y-%m-%d %H:%M:%S.") + f"{moment.microsecond // 1000:03d}"
    return json.dumps(
        {
            "DeviceUDID": device,
            "InstallDir": install_dir,
            "IpcPipeName": pipe,
            "SubPlatform": "",
            "Ticket": f"||{mac}|{stamp}|{sign_secret(key)}",
            "Timestamp": int(moment.timestamp()),
            "TrackId": "",
            "account": "",
            "env": env,
        },
        separators=(",", ":"),
    )


def build_handoff(
    *,
    constants: Constants,
    install_dir: str,
    device: str,
    mac: str,
    now: datetime | None = None,
) -> tuple[str, str, str]:
    """``(mapping name, -Key argument, sealed ticket)`` for one launch."""
    name = MAPPING_PREFIX + secrets.token_hex(16)
    pipe = PIPE_PREFIX + secrets.token_hex(16)
    ticket = ticket_json(
        device=device,
        install_dir=install_dir,
        pipe=pipe,
        mac=mac,
        env=constants.env,
        key=constants.key,
        now=now,
    )
    sealed = seal(ticket.encode("utf-8"), constants.key, constants.iv)
    if len(sealed) >= MAPPING_SIZE:
        raise HandoffError(f"the sealed ticket is {len(sealed)} bytes, too large for the mapping")
    return name, seal(name.encode("ascii"), constants.key, constants.iv), sealed


def device_id(data_dir: Path, prefix: Path) -> str:
    """36 hex digits: the launcher's registry value if it ran, else a value kept per profile."""
    try:
        registry = (prefix / "system.reg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        registry = ""
    match = re.search(r'"DeviceUDID"="([0-9A-Fa-f]{36})"', registry)
    if match:
        return match.group(1).lower()
    kept = data_dir / DEVICE_FILE
    try:
        saved = kept.read_text(encoding="utf-8").strip()
    except OSError:
        saved = ""
    if re.fullmatch(r"[0-9A-Fa-f]{36}", saved):
        return saved.lower()
    made = secrets.token_hex(18)
    _remember(kept, made)
    return made


def adapter_address(data_dir: Path) -> str:
    """The physical adapter's MAC as ``AA:BB:...``, kept per profile so it stays stable."""
    kept = data_dir / MAC_FILE
    try:
        saved = kept.read_text(encoding="utf-8").strip().upper()
    except OSError:
        saved = ""
    if _MAC.fullmatch(saved):
        return saved
    found = _detect_mac()
    if found:
        _remember(kept, found)
    return found


def _remember(path: Path, value: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n", encoding="utf-8")
    except OSError:
        pass


def _detect_mac() -> str:
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return ""
    for name in names:
        if name == "lo" or _VIRTUAL_IFACE.match(name):
            continue
        base = Path("/sys/class/net") / name
        try:
            if not (base / "device").is_symlink():
                continue  # virtual interfaces have no device link
            if (base / "operstate").read_text().strip() != "up":
                continue
            mac = (base / "address").read_text().strip().upper()
        except OSError:
            continue
        if _MAC.fullmatch(mac) and mac != "00:00:00:00:00:00":
            return mac
    return ""


def stage_shim(prefix: Path, data_dir: Path, *, build: bool = True) -> Path:
    """Put the helper inside the prefix and return its Linux path.

    It goes under ``drive_c`` so the game can be started with a ``C:\\`` path even when
    Nadare runs Sandboxed and the rest of the host is not visible. A prebuilt copy is used
    only when its digest matches; otherwise it is built from ``shim_src`` with mingw-w64.
    """
    dest = prefix / "drive_c" / "Games" / ".nadare" / "sp-shim" / SHIM_NAME
    if _plain_file(dest) and SHIM_PREBUILT_SHA256 and _sha256(dest) == SHIM_PREBUILT_SHA256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    built = _usable_prebuilt() or (_build_shim(data_dir) if build else None)
    if built is None:
        raise HandoffError("the launch helper is missing and mingw-w64 is not installed")
    staged = dest.with_name(dest.name + ".nadare-tmp")
    shutil.copyfile(built, staged)
    os.chmod(staged, 0o755)
    os.replace(staged, dest)
    return dest


def shim_argv(
    *,
    prefix: Path,
    install_dir: Path,
    shim: Path,
    name: str,
    key_arg: str,
    sealed: str,
    extra: Iterable[str] = (),
) -> list[str]:
    """The helper's command line, with the game started the way its launcher starts it."""
    return [
        str(shim),
        name,
        key_arg,
        sealed,
        silverpalace.windows_path(prefix, install_dir / silverpalace.GAME_EXE),
        silverpalace.windows_path(prefix, install_dir),
        *extra,
    ]


def _plain_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _usable_prebuilt() -> Path | None:
    if not SHIM_PREBUILT_SHA256 or not _plain_file(SHIM_PREBUILT):
        return None
    return SHIM_PREBUILT if _sha256(SHIM_PREBUILT) == SHIM_PREBUILT_SHA256 else None


def _build_shim(data_dir: Path) -> Path | None:
    compiler = shutil.which("x86_64-w64-mingw32-gcc")
    if compiler is None or not SHIM_SOURCE.is_file():
        return None
    data_dir.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="sp-shim-", dir=data_dir)) / SHIM_NAME
    result = subprocess.run(  # noqa: S603 - fixed compiler and our own source
        # -mwindows: a console program opens a console window on the desktop under Wine.
        [compiler, "-O2", "-Wall", "-Wextra", "-mwindows", "-o", str(out), str(SHIM_SOURCE)],
        capture_output=True,
        text=True,
        check=False,
        env=process.child_environ(),
    )
    return out if result.returncode == 0 and _plain_file(out) else None


__all__ = [
    "Constants",
    "HandoffError",
    "MAPPING_SIZE",
    "adapter_address",
    "build_handoff",
    "device_id",
    "extract_constants",
    "find_launcher_app",
    "seal",
    "shim_argv",
    "stage_shim",
    "ticket_json",
    "unseal",
]
