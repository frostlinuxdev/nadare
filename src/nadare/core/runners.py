# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Proton runner manager, ported from czn-linux ``tools/czn_runners.py``.

A *runner* is an extracted Proton tree containing ``proton`` (and usually
``files/bin/wine``). Nadare looks for runners in its own data dir and in the
places Steam and Heroic already keep them. Pinned releases downloaded from each
project's GitHub Releases are verified against a sha256 recorded after in-game
testing; ``--latest`` (untested) falls back to the published ``.sha512sum``.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import diskspace, download, ownerlease, paths
from .config import profile_value  # the one reader (#1455 R4-11)
from .directkinds import CATALOG_KINDS
from .events import Cancel, Cancelled, Emitter, Event, emitter

log = logging.getLogger("nadare.runners")

GITHUB_API = "https://api.github.com/repos/{repo}/releases"

#: GitHub-controlled hosts a release asset may be fetched from (L6).
_GITHUB_ASSET_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "codeload.github.com",
    "github-releases.githubusercontent.com",
    # GitHub's current release-asset CDN (browser_download_url redirects here).
    "release-assets.githubusercontent.com",
)

#: How long an upstream release lookup is trusted (the release API is slow).
RELEASE_CACHE_SECONDS = 6 * 60 * 60

#: A runner family is "stale" when upstream has not released for this long.
STALE_DAYS = 90


@dataclass(frozen=True)
class RunnerSpec:
    id: str
    name: str
    repo: str
    asset: str  # regex matching the x86_64 tarball
    tested: tuple[str, str] | None  # (tag, sha256) proven in-game, else None
    #: (asset file name, size) of the tested release, so installing it needs no API lookup.
    pinned_asset: tuple[str, int] | None = None


#: Tested tags/sha256s come from czn-linux; ``--latest`` is the only option for
#: runners without a tested pin (its integrity rests on the published .sha512sum).
RUNNERS: dict[str, RunnerSpec] = {
    "cachyos": RunnerSpec(
        "cachyos",
        "Proton-CachyOS",
        "CachyOS/proton-cachyos",
        r"proton-cachyos-[A-Za-z0-9._-]+-x86_64\.tar\.xz",
        (
            "cachyos-11.0-20260703-slr",
            "62ff4b2750180723cc00538608fe687e21d1d91a31ef64ce1a7c9f46c3db310b",
        ),
        ("proton-cachyos-11.0-20260703-slr-x86_64.tar.xz", 335059640),
    ),
    "dwproton": RunnerSpec(
        "dwproton",
        "DW-Proton",
        "dawn-winery/dwproton-mirror",
        r"dwproton-[A-Za-z0-9._-]+-x86_64\.tar\.xz",
        ("dwproton-11.0-17", "dd8af140eacca2bb78ac3cdd641649091dbf65c30c24ede36cef8e875fbb0dd8"),
        ("dwproton-11.0-17-x86_64.tar.xz", 342043716),
    ),
    "ge": RunnerSpec(
        "ge",
        "GE-Proton",
        "GloriousEggroll/proton-ge-custom",
        r"GE-Proton[A-Za-z0-9._-]+-x86_64\.tar\.gz",
        ("GE-Proton11-14", "26bcea3324b68dee68bf6b9b005f4425cdb9c29872e126d790df5abfebe332a8"),
        ("GE-Proton11-14-x86_64.tar.gz", 598620532),
    ),
}

#: Extra directories (besides Nadare's own) that may hold Proton builds.
STEAM_TOOL_DIRS = (
    "~/.local/share/Steam/compatibilitytools.d",
    "~/.steam/root/compatibilitytools.d",
    "~/.steam/steam/compatibilitytools.d",
    "/usr/share/steam/compatibilitytools.d",
    "/usr/lib/steam/compatibilitytools.d",
    "/usr/local/share/steam/compatibilitytools.d",
)
STEAM_COMMON_DIRS = (
    "~/.local/share/Steam/steamapps/common",
    "~/.steam/steam/steamapps/common",
    "~/.steam/root/steamapps/common",
)
SYSTEM_PROTON_DIRS = (
    "/usr/share/proton",
    "/opt/proton",
)


class RunnerError(RuntimeError):
    """A runner could not be listed, downloaded or resolved."""


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------
def _looks_like_runner(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / "proton").is_file():
        return True
    return (path / "files" / "bin" / "wine").is_file()


def looks_like_runner(path: Path | str) -> bool:
    """Whether ``path`` is a Proton or Wine tree Nadare can start (the launcher's rule)."""
    try:
        return _looks_like_runner(Path(path).expanduser())
    except (OSError, ValueError):
        return False


def _expand(value: str) -> Path:
    return Path(os.path.expanduser(value))


def nadare_runners() -> list[Path]:
    root = paths.runners_dir()
    if not root.is_dir():
        return []
    # Skip our own hidden work trees (``.unpack-*`` staging and ``.<name>.old-*``
    # crash leftovers); a leftover must never be discovered or selected (NV-3).
    return sorted(
        p for p in root.iterdir() if not p.name.startswith(".") and _looks_like_runner(p)
    )


def steam_runners() -> list[Path]:
    """Runners installed under Steam's compatibilitytools.d / common dirs."""
    found: list[Path] = []
    for base in STEAM_TOOL_DIRS:
        d = _expand(base)
        if d.is_dir():
            found.extend(p for p in d.iterdir() if _looks_like_runner(p))
    for base in STEAM_COMMON_DIRS:
        d = _expand(base)
        if d.is_dir():
            found.extend(p for p in d.glob("Proton*") if _looks_like_runner(p))
    for base in SYSTEM_PROTON_DIRS:
        d = Path(base)
        if d.is_dir():
            found.extend(p for p in d.iterdir() if _looks_like_runner(p))
    return _unique(found)


def all_runners() -> list[Path]:
    """Every locally available runner, Nadare's own first, de-duplicated."""
    return _unique(nadare_runners() + steam_runners())


def _unique(paths_in: list[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths_in:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def runner_version(runner: Path) -> str:
    """``version`` file contents from a runner, else the directory name."""
    try:
        return (runner / "version").read_text(encoding="utf-8").strip() or runner.name
    except (OSError, ValueError):
        return runner.name


_PREFIX_VERSION_RE = re.compile(r'^CURRENT_PREFIX_VERSION\s*=\s*["\']([^"\']+)["\']', re.M)


def _small_text(path: Path, limit: int = 1 << 20) -> str | None:
    """A regular file's start as text; a link or anything odd is ``None``."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return None


def prefix_upgrade(
    prefix: str | os.PathLike[str], runner: str | os.PathLike[str]
) -> tuple[str, str] | None:
    """``(old, new)`` when ``runner`` will upgrade ``prefix`` before the game starts (#1422).

    Proton keeps its prefix version in ``<compatdata>/version`` (Nadare's prefix is the
    compatdata) and upgrades the prefix when its own ``CURRENT_PREFIX_VERSION`` differs: about
    40 s with no output. ``None`` when nothing will happen or it cannot be told (a new prefix,
    a runner without that line).
    """
    script = _small_text(Path(runner) / "proton")
    found = _PREFIX_VERSION_RE.search(script or "")
    old = _small_text(Path(prefix) / "version", 4096)
    if not found or old is None:
        return None
    old = old.strip()
    new = found.group(1).strip()
    if not old or old == new:
        return None
    return old, new


def proton_binary(runner: Path) -> Path:
    """The ``proton`` launcher inside a runner."""
    return runner / "proton"


def wine_binary(runner: Path) -> Path | None:
    """The ``wine`` binary inside a runner, when the layout has one."""
    for rel in ("files/bin/wine", "bin/wine"):
        candidate = runner / rel
        if candidate.is_file():
            return candidate
    return None


def _runner_rank(path: Path) -> tuple[int, tuple[int, ...], str]:
    """Sort key for ``latest``/``auto``: Nadare-installed, then newest version.

    ``all_runners()`` is path-sorted, so picking the last entry silently chose a
    lexicographically greatest (not newest) build.  Rank explicitly instead (L4).
    """
    own = 1 if path in nadare_runners() else 0
    numbers = tuple(int(part) for part in re.findall(r"\d+", runner_version(path)))
    return (own, numbers, path.name)


def resolve_runner(value: str | os.PathLike[str] | None) -> Path | None:
    """Resolve a profile ``runner`` value.

    Accepts an absolute/relative path, a directory name under
    ``paths.runners_dir()``, or ``"latest"``/``"auto"``. Returns ``None`` when
    the value is empty; raises :class:`RunnerError` when it cannot be found.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in RUNNERS:
        # A family id means that family's tested, pinned build.
        pinned = installed_pinned(text)
        if pinned is not None:
            return pinned
        tag = pinned_tag(text) or text
        raise RunnerError(f"the tested {RUNNERS[text].name} ({tag}) is not installed yet")
    if text in ("latest", "auto"):
        candidates = all_runners()
        if not candidates:
            raise RunnerError("no Proton runner installed; install one first")
        return max(candidates, key=_runner_rank)
    candidate = Path(text).expanduser()
    by_name = not candidate.is_absolute() and os.sep not in text
    if not candidate.is_absolute():
        candidate = paths.runners_dir() / text
    if _looks_like_runner(candidate):
        return candidate
    # A runner tag names an installed build whose folder has a suffix
    # ("GE-Proton11-7" -> "GE-Proton11-7-x86_64"). Match the exact name first,
    # then the whole tag, never a prefix (9-1 must not pick 9-10).
    if by_name:
        available = all_runners()
        for path in available:
            if path.name.lower() == text.lower():
                return path
        for path in available:
            if matches_tag(path.name, text):
                return path
    available = ", ".join(p.name for p in all_runners()) or "none"
    raise RunnerError(f"runner {text!r} not found (installed: {available})")


def list_runners() -> list[dict[str, Any]]:
    """Metadata for the UI: Nadare-installed runners plus system/Steam ones."""
    own = {str(p.resolve()): p for p in nadare_runners() if p.exists()}
    rows: list[dict[str, Any]] = []
    for path in all_runners():
        key = str(path.resolve()) if path.exists() else str(path)
        rows.append(
            {
                "name": path.name,
                "path": str(path),
                "version": runner_version(path),
                "source": "nadare" if key in own else "system",
                "tested": False,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# GitHub release resolution
# ---------------------------------------------------------------------------
def _release(spec: RunnerSpec, tag: str | None, *, timeout: int = 30) -> dict[str, Any]:
    url = GITHUB_API.format(repo=spec.repo) + (f"/tags/{tag}" if tag else "/latest")
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("NADARE_GITHUB_TOKEN", "").strip()
    try:
        if token:
            try:
                rel = download.fetch_json(
                    url, headers={**headers, "Authorization": f"Bearer {token}"}, timeout=timeout
                )
            except download.DownloadError as exc:
                if "HTTP 401" not in str(exc):
                    raise
                # A dead token must not break the lookup, but it must not hide either.
                print(
                    "nadare: NADARE_GITHUB_TOKEN was rejected by GitHub (expired or revoked); "
                    "continuing without it",
                    file=sys.stderr,
                )
                rel = download.fetch_json(url, headers=headers, timeout=timeout)
        else:
            rel = download.fetch_json(url, headers=headers, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise RunnerError(f"cannot query {spec.repo}: {exc}") from exc
    raw_assets = rel.get("assets", []) if isinstance(rel, dict) else None
    if not isinstance(raw_assets, list):
        raise RunnerError(f"unexpected release data from {spec.repo}")
    assets = {a.get("name"): a for a in raw_assets if isinstance(a, dict)}
    tar = next((a for name, a in assets.items() if name and re.fullmatch(spec.asset, name)), None)
    if tar is None:
        raise RunnerError(f"{spec.name} {rel.get('tag_name')} has no x86_64 tarball")
    # The asset name is network-controlled and becomes a path under cache_dir();
    # require a single, safe filename component (H1).
    asset_name = str(tar.get("name") or "")
    if Path(asset_name).name != asset_name or not re.fullmatch(r"[A-Za-z0-9._-]+", asset_name):
        raise RunnerError(f"unsafe runner asset name: {asset_name!r}")
    stem = re.sub(r"\.tar\.(xz|gz)$", "", asset_name)
    return {
        "tag": rel.get("tag_name", tag or "latest"),
        "published_at": rel.get("published_at"),
        "tar": tar,
        "sum": assets.get(stem + ".sha512sum"),
    }


def _pinned_release(spec: RunnerSpec) -> dict[str, Any]:
    """The tested release, built from the pin alone: no API call, so no rate limit."""
    assert spec.tested is not None and spec.pinned_asset is not None
    tag = spec.tested[0]
    name, size = spec.pinned_asset
    return {
        "tag": tag,
        "published_at": None,
        "tar": {
            "name": name,
            "size": size,
            "browser_download_url": f"https://github.com/{spec.repo}/releases/download/{tag}/{name}",
        },
        "sum": None,
    }


def latest_tag(runner_id: str) -> str | None:
    spec = _spec(runner_id)
    try:
        return str(_release(spec, None)["tag"])
    except RunnerError:
        return None


#: repo -> (monotonic fetched_at, payload|None); ``None`` is a cached failure.
_LATEST_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}
_LATEST_LOCK = threading.Lock()


def _latest_release(spec: RunnerSpec, *, now: float | None = None) -> dict[str, Any] | None:
    """Latest upstream release for ``spec``, cached for six hours.

    Returns ``None`` (also cached) when the network or API is unavailable, so
    an offline doctor run reports "unknown" instead of hanging.  The cache is
    locked: ``runner_info`` may be called from UI/doctor threads (L5).
    """
    stamp = time.monotonic() if now is None else now
    with _LATEST_LOCK:
        cached = _LATEST_CACHE.get(spec.repo)
        if cached is not None and stamp - cached[0] < RELEASE_CACHE_SECONDS:
            return cached[1]
    payload: dict[str, Any] | None
    try:
        rel = _release(spec, None)
        payload = {"tag": rel["tag"], "published_at": rel.get("published_at")}
    except RunnerError:
        payload = None
    with _LATEST_LOCK:
        _LATEST_CACHE[spec.repo] = (stamp, payload)
    return payload


def clear_release_cache() -> None:
    """Drop the cached upstream release lookups (tests, or a forced refresh)."""
    with _LATEST_LOCK:
        _LATEST_CACHE.clear()


_FAMILY_NEEDLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ge", ("ge-proton", "proton-ge")),
    ("dwproton", ("dwproton", "dw-proton")),
    ("cachyos", ("proton-cachyos", "cachyos")),
)


def runner_family(runner: str | os.PathLike[str]) -> str | None:
    """Map an installed runner path/name to a :data:`RUNNERS` id."""
    # A path is judged by its folder name: a parent called "ge-proton-tests" must not
    # make an unrelated runner look like GE-Proton.
    text = (Path(str(runner)).name if os.sep in str(runner) else str(runner)).lower()
    for runner_id, needles in _FAMILY_NEEDLES:
        if any(needle in text for needle in needles):
            return runner_id
    return None


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def is_stale(published_at: str | None, *, now: datetime | None = None) -> bool:
    """True when an upstream release is older than :data:`STALE_DAYS`."""
    released = _parse_date(published_at)
    if released is None:
        return False
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment - released > timedelta(days=STALE_DAYS)


def runner_info(
    runner: str | os.PathLike[str], *, now: datetime | None = None
) -> dict[str, Any]:
    """Metadata for one installed runner, including upstream freshness.

    ``latest_tag``/``latest_published`` come from the GitHub releases API
    (cached six hours); both stay ``None`` when offline. ``stale`` means the
    family's newest upstream release is older than 90 days; ``outdated`` means
    the installed version differs from that latest tag.
    """
    path = Path(runner)
    version = runner_version(path)
    # Proton's ``version`` file is "<unix time> <name>"; the name is the tag.
    tag = version.split()[-1] if version.split() else version
    family = runner_family(path)
    latest_tag_value: str | None = None
    latest_published: str | None = None
    stale: bool | None = None
    outdated: bool | None = None
    if family is not None:
        payload = _latest_release(_spec(family))
        if payload is not None:
            latest_tag_value = str(payload.get("tag") or "") or None
            latest_published = payload.get("published_at")
            stale = is_stale(latest_published, now=now)
            if latest_tag_value:
                outdated = tag.strip() != latest_tag_value.strip()
    recommended = is_recommended(path)
    if recommended:
        # The tested pin is the one to use; a newer upstream build is untested,
        # so the pin is not "outdated" just because something newer exists.
        outdated = False
    return {
        "name": path.name,
        "path": str(path),
        "version": version,
        "tag": tag,
        "family": family,
        "latest_tag": latest_tag_value,
        "latest_published": latest_published,
        "stale": stale,
        "outdated": outdated,
        "recommended": recommended,
        "pinned_tag": pinned_tag(family) if family else None,
    }


def stale_suggestion(info: Mapping[str, Any]) -> str | None:
    """A short upgrade hint for a stale runner family, or ``None``."""
    if not info.get("stale"):
        return None
    family = info.get("family")
    date = str(info.get("latest_published") or "")[:10]
    if family == "cachyos":
        newer = _latest_release(_spec("ge"))
        if newer and newer.get("tag"):
            return (
                f"Proton-CachyOS has not released since {date}; "
                f"GE-Proton {newer['tag']} is newer"
            )
        return f"Proton-CachyOS has not released since {date}; check the GE-Proton runner"
    return f"{info.get('name')} looks stale (last upstream release {date})"


def _spec(runner_id: str) -> RunnerSpec:
    if runner_id not in RUNNERS:
        raise RunnerError(f"unknown runner {runner_id!r}; have: {', '.join(RUNNERS)}")
    from . import runnerindex

    return runnerindex.effective(RUNNERS[runner_id])


# ---------------------------------------------------------------------------
# the recommended (tested, pinned) runner
# ---------------------------------------------------------------------------
#: The runner family a profile uses when it names none.
DEFAULT_FAMILY = "dwproton"

#: Games that default to GE-Proton instead: GFL2 Haoplay's sign-in window only works under
#: native Wayland on GE-Proton (DW-Proton froze on it). Only where DXVK can run: GE-Proton has
#: no DXVK-Sarek, so below Vulkan 1.3 these stay on DW-Proton, which switches to Sarek by
#: itself.
GE_DEFAULT_KINDS = frozenset({"direct-gfl2-haoplay"})


def default_family(kind: str | None, *, deck_mode: bool = False) -> str:
    """The runner family a game of backend ``kind`` uses when its profile names none.

    ``deck_mode``: Steam Deck mode is on for this game (see :mod:`steamdeck`). DW-Proton turns
    Steam Input off under native Wayland; GE-Proton keeps it on, so the Deck takes GE-Proton
    (only for :data:`steamdeck.KINDS`).
    """
    from . import steamdeck

    if kind in GE_DEFAULT_KINDS or (deck_mode and kind in steamdeck.KINDS):
        from . import graphics  # lazy: the Vulkan probe is only needed for these games

        if graphics.dxvk_ok():
            return "ge"
    return DEFAULT_FAMILY


def pinned_tag(family: str) -> str | None:
    """The tested release tag for ``family`` (its sha256 is pinned), if any."""
    spec = _spec(family) if family in RUNNERS else None
    return spec.tested[0] if spec is not None and spec.tested is not None else None


def matches_tag(name: str, tag: str) -> bool:
    """True when ``name`` is that exact release (not ``-14`` inside ``-140``/``-14.1``)."""
    pattern = r"(?<![0-9A-Za-z])" + re.escape(tag) + r"(?![0-9A-Za-z.])"
    return re.search(pattern, name, re.IGNORECASE) is not None


def is_recommended(runner: str | os.PathLike[str]) -> bool:
    """True when ``runner`` is the tested pinned release of its family."""
    family = runner_family(runner)
    tag = pinned_tag(family) if family else None
    return bool(tag) and matches_tag(Path(str(runner)).name, str(tag))


_ARCH_SUFFIX = re.compile(r"[-_.](x86_64|amd64|aarch64|arm64|i[3-6]86)$", re.IGNORECASE)


def _name_numbers(name: str) -> tuple[int, ...]:
    """The version numbers in a build or tag name; the arch suffix (``x86_64``) is not one."""
    return tuple(int(part) for part in re.findall(r"\d+", _ARCH_SUFFIX.sub("", name)))


def standing(runner: str | os.PathLike[str]) -> str:
    """Where a runner stands against its family's tested pin.

    ``"recommended"`` the pin itself, ``"older"`` an earlier build of the family (tested
    pins of the past are among these: old, not untested), ``"untested"`` a newer build or one
    of a family without a pin, ``"custom"`` anything that is not a known family.
    """
    family = runner_family(runner)
    if not family:
        return "custom"
    if is_recommended(runner):
        return "recommended"
    tag = pinned_tag(family)
    mine = _name_numbers(Path(str(runner)).name)
    pin = _name_numbers(tag) if tag else ()
    if mine and pin and mine < pin:
        return "older"
    return "untested"


def installed_pinned(family: str = DEFAULT_FAMILY) -> Path | None:
    """The already-installed pinned release of ``family``, or ``None``.

    Looks in Nadare's own folder first, then Steam's tool dirs, so a pinned build
    someone already has is reused and never downloaded again.
    """
    tag = pinned_tag(family)
    if not tag:
        return None
    own = set(nadare_runners())
    for path in all_runners():
        if runner_family(path) != family or not _is_pin_folder(path.name, tag):
            continue
        # Our downloads already proved the release by sha256, but files can go missing later.
        # A copy from elsewhere must also show it is that release.
        if (_own_copy_intact(path) if path in own else _is_complete_release(path, tag)):
            return path
    return None


#: In a verified download whose layout lacks files we expect (a newer upstream layout): the
#: files that were absent then. Only more missing files than that count as damage (#1735).
_LAYOUT_NOTE = ".nadare-accepted-layout"


def _own_copy_intact(path: Path) -> bool:
    missing = _missing_core_files(path)
    if not missing:
        return True
    try:
        accepted = set((path / _LAYOUT_NOTE).read_text(encoding="utf-8").split())
    except (OSError, ValueError):
        return False
    return set(missing) <= accepted


#: The Windows side of Wine every game loads first; a tree without them cannot start anything.
_CORE_DLLS = ("ntdll.dll", "kernel32.dll", "kernelbase.dll")


def _is_pin_folder(name: str, tag: str) -> bool:
    """True when folder ``name`` is the release ``tag`` unpacked: the tag, then at most an arch
    suffix. ``…-11.0-17-x86_64_v3`` or ``…-11.0-17-custom`` is another build (``matches_tag``
    alone accepted them)."""
    pattern = r"(?<![0-9A-Za-z])" + re.escape(tag) + r"(?:[-_.](?:x86_64|amd64))?"
    return re.search(pattern + r"\Z", name, re.IGNORECASE) is not None


def _is_complete_release(path: Path, tag: str) -> bool:
    """Whether a runner Nadare did not install is release ``tag`` and has Wine's core files."""
    try:
        words = (path / "version").read_text(encoding="utf-8", errors="replace").split()
        if tag.lower() not in (word.lower() for word in words):
            return False
        return not _missing_core_files(path)
    except (OSError, ValueError):
        return False


def _missing_core_files(path: Path) -> tuple[str, ...]:
    """Wine's required files, shared by our downloads and Steam release checks.

    All three DLLs must live together in lib or lib64, as in the release check.
    Report the closer layout when neither is complete.
    """
    missing = tuple(
        name for name in ("proton", "files/bin/wine") if not (path / name).is_file()
    )
    layouts = []
    for lib in ("lib", "lib64"):
        windows = path / "files" / lib / "wine" / "x86_64-windows"
        dlls = tuple(dll for dll in _CORE_DLLS if not (windows / dll).is_file())
        if not dlls:
            return missing
        layouts.append(dlls)
    return missing + min(layouts, key=len)


def launch_facts(proton: str | os.PathLike[str] | None, *, wine: str | None = None) -> dict:
    """What a launch ran on, for the game page (#1732): the runner's name, whether it is the
    recommended build (the one :func:`installed_pinned` picks), and the default's tag.

    ``proton`` is the Proton tree used, or ``None`` for plain Wine (``wine`` names its binary).
    """
    default = pinned_tag(DEFAULT_FAMILY) or DEFAULT_FAMILY
    if proton is None:
        name = f"Wine ({wine})" if wine else "system Wine"
        return {"runner": name, "runner_recommended": False, "runner_default": default}
    path = Path(proton)
    words = runner_version(path).split()
    name = words[-1] if words else path.name
    family = runner_family(path)
    pinned = installed_pinned(family) if family else None
    try:
        recommended = pinned is not None and pinned.resolve() == path.resolve()
    except OSError:
        recommended = False
    return {"runner": name, "runner_recommended": recommended, "runner_default": default}


def installed_family(family: str) -> Path | None:
    """The newest installed build of ``family``, pinned or not, or ``None``.

    This is the build CZN falls back to when the pinned release cannot be
    downloaded, so cleanup must treat it as in use too.
    """
    candidates = [p for p in all_runners() if runner_family(p) == family]
    return max(candidates, key=_runner_rank) if candidates else None


def ensure_pinned(
    family: str = DEFAULT_FAMILY,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
) -> Path:
    """The pinned release of ``family``: reuse an installed copy, else download it once."""
    found = installed_pinned(family)
    if found is not None:
        return found
    say = emitter(emit)
    tag = pinned_tag(family)
    for path in nadare_runners():
        if runner_family(path) == family and tag and _is_pin_folder(path.name, tag):
            missing = _missing_core_files(path)
            if missing:
                say(Event("log", f"runner {path.name} is missing files {', '.join(missing)}; "
                          "downloading it again"))
    found = install(family, latest=False, emit=emit, cancel=cancel)
    missing = _missing_core_files(found)
    if missing:
        # A verified release may have changed its layout. Let this launch use it;
        # never retry the download merely because our file check is out of date.
        warning = (f"runner {found.name} is missing files {', '.join(missing)} "
                   "after download; using it anyway")
        log.warning(warning)
        say(Event("log", f"Warning: {warning}"))
        try:
            (found / _LAYOUT_NOTE).write_text("\n".join(missing) + "\n", encoding="utf-8")
        except OSError:
            pass  # Without the note the next launch downloads again; never fail this one.
    return found


def _github_asset_host_allowed(url: str) -> bool:
    """True when ``url`` is an ``https`` GitHub-controlled asset location.

    Used as the per-hop ``redirect_allowed`` callback so the ``.sha512sum``
    trust anchor cannot be redirected off GitHub (NV-2).
    """
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme == "https" and host in _GITHUB_ASSET_HOSTS


def _published_sha512(sum_asset: Mapping[str, Any]) -> str:
    url = str(sum_asset.get("browser_download_url") or "")
    if not url:
        raise RunnerError("release has no .sha512sum asset")
    # The sum URL comes from the same JSON as the artifact, so pin it to a
    # GitHub-controlled host rather than trusting an arbitrary redirect target (L6);
    # every redirect hop must stay on that host too (NV-2).
    if not _github_asset_host_allowed(url):
        raise RunnerError(f"refusing .sha512sum from untrusted host: {url}")
    try:
        text = download.http_get(
            url, timeout=30, redirect_allowed=_github_asset_host_allowed
        ).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        raise RunnerError(f"cannot fetch .sha512sum: {exc}") from exc
    parts = text.split()
    if not parts:
        raise RunnerError("release .sha512sum asset is empty")
    return parts[0].lower()


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------
def _drop(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def install(
    runner_id: str,
    *,
    latest: bool = False,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
) -> Path:
    """Download, verify and extract one runner. Returns its directory."""
    say = emitter(emit)
    spec = _spec(runner_id)
    if not latest and spec.tested is None:
        raise RunnerError(f"{spec.name} has no tested release yet; use latest=True")
    tag, pinned = (None, None) if latest else spec.tested

    use_pin = not latest and spec.pinned_asset is not None
    rel = _pinned_release(spec) if use_pin else _release(spec, tag)
    tar = rel["tar"]
    size = int(tar.get("size") or 0)
    forward = say

    def say(event: Event) -> None:
        # Keep nested download/extract events separate from the game's own transfers.
        data = dict(event.data or {})
        data.update(runner=runner_id, tag=rel["tag"])
        data["runner_finished"] = event.kind == "done" and bool(data.get("path"))
        forward(Event(event.kind, event.message, event.progress, data))

    say(
        Event(
            "status",
            f"{spec.name} {rel['tag']} ({diskspace.human_size(size)}) from github.com/{spec.repo}",
            data={"runner": runner_id, "tag": rel["tag"], "tested": not latest, "total": size},
        )
    )

    expected_sha512: str | None = None
    expected_sha256: str | None = None
    if pinned is None:
        # GitHub's per-asset ``digest`` is a generic fallback when a project
        # does not publish a .sha512sum file. Refuse only when neither exists.
        gh_digest = str(tar.get("digest") or "").removeprefix("sha256:").strip().lower()
        if rel["sum"]:
            expected_sha512 = _published_sha512(rel["sum"])
        elif gh_digest:
            expected_sha256 = gh_digest
        else:
            raise RunnerError(
                f"{spec.name} {rel['tag']} publishes no .sha512sum or asset digest; cannot verify"
            )

    cache = paths.cache_dir() / "runners"
    cache.mkdir(parents=True, exist_ok=True)
    tar_path = cache / str(tar["name"])
    if size:
        diskspace.check_space(cache, size)
        runners_root = paths.runners_dir()
        runners_root.mkdir(parents=True, exist_ok=True)
        diskspace.check_space(runners_root, size * 3)  # extracted > compressed

    # The artifact URL comes from the same untrusted JSON as the checksum, so
    # pin its host too rather than trusting an arbitrary redirect target (NV-2).
    tar_url = str(tar.get("browser_download_url") or "")
    if not _github_asset_host_allowed(tar_url):
        raise RunnerError(f"refusing runner tarball from untrusted host: {tar_url}")

    # Two installs of the same runner must not share (and unlink) one cache file:
    # serialise them on a per-asset lock. The loser then finds the runner installed.
    with _asset_lock(cache, str(tar["name"])):
        if installed_pinned(runner_id) is not None and not latest:
            found = installed_pinned(runner_id)
            assert found is not None
            say(Event("done", f"installed {found.name}", data={"path": str(found)}))
            return found
        result = _reuse_verified(
            tar_path,
            sha256=pinned or expected_sha256,
            sha512=expected_sha512,
            size=size or None,
            say=say,
        ) or download.download(
            tar_url,
            tar_path,
            expected_sha256=pinned or expected_sha256,
            expected_sha512=expected_sha512,
            expected_size=size or None,
            headers={"Accept": "application/octet-stream"},
            emit=say,
            cancel=cancel,
            redirect_allowed=_github_asset_host_allowed,
        )

        try:
            dest = _extract(result.path, cancel=cancel, emit=say)
        except Cancelled:
            # Keep the verified tarball: _reuse_verified takes it on the retry (audit 11-30).
            raise
        except BaseException:
            _drop(result.path)
            raise
        _drop(result.path)

    source = "pinned sha256" if pinned else ("asset digest" if expected_sha256 else "sha512")
    say(Event("log", f"checksum ok ({source})"))
    say(
        Event(
            "done",
            f"installed {dest.name}",
            data={"path": str(dest), "tag": rel["tag"], "tested": not latest},
        )
    )
    return dest


def _reuse_verified(
    tar_path: Path,
    *,
    sha256: str | None,
    sha512: str | None,
    size: int | None,
    say: Emitter,
) -> download.DownloadResult | None:
    """The tarball a crash during the unpack left in the cache, when it still verifies (#1417).

    Only a real file (never a link) that matches the release's own checksum is reused;
    anything else is downloaded again as before.
    """
    if not (sha256 or sha512):
        return None
    try:
        if tar_path.is_symlink() or not tar_path.is_file():
            return None
    except OSError:
        return None
    try:
        if size is not None and tar_path.stat().st_size != size:
            return None
        digests = download.hash_file(tar_path, ("sha256", "sha512"))
    except OSError:
        return None
    if (sha256 and digests["sha256"].lower() != sha256.lower()) or (
        sha512 and digests["sha512"].lower() != sha512.lower()
    ):
        return None
    say(Event("log", f"reused the verified download already in the cache: {tar_path.name}"))
    return download.DownloadResult(
        tar_path,
        tar_path.stat().st_size,
        digests["sha256"],
        digests["sha512"],
        resumed=True,
    )


#: A ``.unpack-*`` directory younger than this may belong to a live installer.
_STALE_UNPACK_SECONDS = 6 * 3600
_OWNER_MARKER = ownerlease.MARKER


def _prune_stale(root: Path) -> None:
    """Remove hidden ``.unpack-*``/``.<name>.old-*`` crash leftovers (NV-3).

    A hidden work tree is only pruned when no live owner holds its lease
    (:mod:`ownerlease`, seen from any PID namespace, #1494); an ``.unpack-*``
    directory must also be old. That keeps a concurrent installer's ``.old-*``
    backup safe during its swap window, and ``.unpack-*`` staging trees are
    never wiped while in use. Unknown ownership waits until the folder is old.
    """
    for pattern in (".*.old-*", ".unpack-*"):
        for leftover in root.glob(pattern):
            if not ownerlease.may_remove(leftover, unknown_min_age=_STALE_UNPACK_SECONDS):
                continue
            if pattern == ".unpack-*":
                try:
                    age = time.time() - leftover.stat().st_mtime
                except OSError:
                    continue
                if age < _STALE_UNPACK_SECONDS:
                    continue
            shutil.rmtree(leftover, ignore_errors=True)


#: A runner tarball unpacks to ~1.6 GB in a few tens of thousands of files; these
#: caps stop a malicious or corrupt archive from filling the disk.
_MAX_UNPACKED_BYTES = 16 * 1024**3
_MAX_MEMBERS = 300_000


class _asset_lock:  # noqa: N801 - used like a context manager function
    """An exclusive file lock for one cached asset (blocks until it is free)."""

    def __init__(self, cache: Path, name: str) -> None:
        self._path = cache / f".{name}.lock"
        self._handle: Any = None

    def __enter__(self) -> _asset_lock:
        self._handle = open(self._path, "w")  # noqa: SIM115 - held until __exit__
        fcntl.flock(self._handle, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc: object) -> None:
        try:
            fcntl.flock(self._handle, fcntl.LOCK_UN)
        finally:
            self._handle.close()


def _extract(tar_path: Path, *, cancel: Cancel | None, emit: Emitter) -> Path:
    root = paths.runners_dir()
    root.mkdir(parents=True, exist_ok=True)
    _prune_stale(root)
    tmp = Path(tempfile.mkdtemp(prefix=".unpack-", dir=str(root)))
    leases: list[ownerlease.Lease] = []
    try:
        leases.append(ownerlease.take(tmp))
        emit(Event("status", "unpacking runner", data={"stage": "extract"}))
        # The transfer is over (the bar said 100%); unpacking a runner is minutes of work,
        # so the step line must say what is happening instead of the finished download.
        emit(Event("step", "Unpacking the runner…", data={"stage": "extract"}))
        if cancel is not None:
            cancel.raise_if_cancelled()
        try:
            with tarfile.open(tar_path) as archive:
                # Extract member-by-member so a large archive can be cancelled
                # mid-way (L7); filter="data" rejects absolute paths, escaping
                # links, devices and setuid bits (Python 3.12+).
                expected: list[str] = []
                unpacked = 0
                for member in archive:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    unpacked += max(member.size, 0)
                    if len(expected) >= _MAX_MEMBERS or unpacked > _MAX_UNPACKED_BYTES:
                        raise RunnerError("unpack refused: the archive is far larger than a runner")
                    archive.extract(member, tmp, filter="data")
                    expected.append(member.name)
        except tarfile.TarError as exc:
            raise RunnerError(f"unpack failed: {exc}") from exc
        # The tree must match the archive's member list, so a tree that was
        # truncated underneath us is never installed.
        missing = [n for n in expected if not os.path.lexists(tmp / n)]
        if missing:
            raise RunnerError(
                f"unpack incomplete: {len(missing)} of {len(expected)} entries missing"
            )
        tops = [d for d in tmp.iterdir() if d.is_dir()]
        if len(tops) != 1 or not _looks_like_runner(tops[0]):
            raise RunnerError("unexpected tarball layout (no <dir>/proton)")
        if cancel is not None:
            cancel.raise_if_cancelled()  # a cancel during unpacking must not still install
        dest = root / tops[0].name
        # Never delete the working install before the replacement is in place
        # (M4): move the old tree aside, swap the new one in, and only then
        # remove the old copy. If the swap fails, restore the old tree.
        stale: Path | None = None
        if dest.exists():
            stale = root / f".{dest.name}.old-{uuid.uuid4().hex}"
            # Hold this install's lease on the tree BEFORE it becomes a hidden backup, so a
            # concurrent _prune_stale, in any PID namespace, never sees it unowned (NV-3,
            # #974, #1494). Without a marker it is unknown, and kept until old.
            try:
                leases.append(ownerlease.take(dest))
            except ownerlease.LeaseHeld as exc:
                raise RunnerError(f"{dest.name} is being replaced by another install") from exc
            except OSError:
                pass
            try:
                os.replace(dest, stale)
            except BaseException:
                try:
                    (dest / _OWNER_MARKER).unlink()
                except OSError:
                    pass
                raise
        try:
            os.replace(tops[0], dest)
        except BaseException:
            if stale is not None and not dest.exists():
                os.replace(stale, dest)
                try:
                    (dest / _OWNER_MARKER).unlink()
                except OSError:
                    pass
            raise
        if stale is not None:
            shutil.rmtree(stale, ignore_errors=True)
        return dest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        for lease in leases:
            lease.release()


#: Backends whose profiles use :data:`DEFAULT_FAMILY` when they name no runner.
PROTON_DEFAULT_BACKENDS = frozenset(
    {
        "stove-czn",
        "arknights-yostar",
        "stellasora-yostar",
        "hbr-yostar",
        "azurpromilia-jp-yostar",
        "wine",
        *CATALOG_KINDS,
    }
)


def runner_size(runner: str | os.PathLike[str]) -> int:
    """Bytes a runner folder occupies (symlinks are not followed)."""
    total = 0
    stack = [str(runner)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


#: Kept for existing callers; see :func:`profile_value`.
_profile_value = profile_value


def profile_runner_value(profile: Mapping[str, Any]) -> str:
    """The profile's runner setting, top level or ``extra``, as the backends read it."""
    value = profile_value(profile, "proton_runner") or profile_value(profile, "runner")
    return str(value).strip() if value not in (None, "") else ""


def _named_build(profile: Mapping[str, Any]) -> str | None:
    """The one runner build a profile is fixed to (its folder name), or ``None`` when it follows a
    pin, an alias or nothing a family can be read from."""
    value = profile_runner_value(profile)
    if value and value.lower() not in ("wine", "system", "none", "latest", "auto"):
        if value in RUNNERS:
            return None  # a family id follows that family's pin
        return Path(value).expanduser().name or None
    wine = str(profile_value(profile, "wine_binary") or "").strip()
    if wine:
        # A custom Wine inside a runner tree (``…/dwproton-11.0-15/files/bin/wine``).
        for parent in Path(wine).expanduser().parents:
            if runner_family(parent.name):
                return parent.name
    return None


def behind_pin(profile: Mapping[str, Any]) -> tuple[str, str] | None:
    """``(build, pin)`` when a profile fixed to one build is older than its family's pin (#1595).

    A profile that follows the pin (no runner, a family id, ``latest``) gets new builds on its
    own; one that names a build, or a ``wine_binary`` inside one, stays put and can fall behind.
    """
    build = _named_build(profile)
    if not build or standing(build) != "older":
        return None
    family = runner_family(build)
    tag = pinned_tag(family) if family else None
    return (build, tag) if tag else None


def runner_usage(profiles: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """Which profiles use which Nadare-installed runner (path -> profile names).

    A profile uses a runner when it names it by path or folder, by family id
    (``dwproton`` means that family's pinned build), by ``latest``/``auto``, or
    names nothing on a backend that defaults to the pinned DW-Proton.
    """
    # Several entries can resolve to one folder (a symlink and its target): a game
    # that uses it uses every alias, so none of them may be offered for deletion.
    installed: dict[str, Path] = {}
    by_resolved: dict[str, list[str]] = {}
    for p in nadare_runners():
        key = str(p.resolve())
        installed.setdefault(key, p)
        by_resolved.setdefault(key, []).append(str(p))
    usage: dict[str, list[str]] = {
        alias: [] for aliases in by_resolved.values() for alias in aliases
    }

    for name, profile in profiles.items():
        value = profile_runner_value(profile)
        if value.lower() in ("wine", "system", "none"):
            value = ""  # these words mean the default runner (#1324): that runner is in use
        targets: list[Path | None] = []
        if not value:
            backend = profile.get("backend")
            if backend in PROTON_DEFAULT_BACKENDS:
                targets.append(installed_pinned(default_family(backend)))
                # Steam Deck mode may run it on GE-Proton; the setting is not known here, so
                # the GE pin counts too and never looks free while this game could need it.
                if backend in _deck_kinds() and _on_a_deck():
                    targets.append(installed_pinned(default_family(backend, deck_mode=True)))
        elif value in RUNNERS:
            # When the pin is not installed, CZN launches with the newest installed
            # build of that family instead: keep that fallback as well.
            targets.append(installed_pinned(value) or installed_family(value))
        elif value in ("latest", "auto"):
            try:
                targets.append(resolve_runner(value))
            except RunnerError:
                pass
        elif value.lower() not in ("wine", "system", "none"):
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = paths.runners_dir() / value
            targets.append(candidate)
            # Some backends match a tag by substring ("GE-Proton11-7" finds
            # "GE-Proton11-7-x86_64"). Count every installed runner that matches, so
            # a runner that is really in use is never offered for deletion.
            wanted = value.lower()
            if not candidate.exists() and os.sep not in value:
                targets.extend(p for p in installed.values() if wanted in p.name.lower())
        targets.append(_runner_holding(profile, by_resolved))  # P05 F1: a custom wine_binary
        for target in targets:
            if target is None:
                continue
            try:
                key = str(target.resolve())
            except OSError:
                continue
            for alias in by_resolved.get(key, []):
                usage[alias].append(str(name))
    return usage


def _deck_kinds() -> frozenset[str]:
    from . import steamdeck

    return steamdeck.KINDS


def _on_a_deck() -> bool:
    from . import steamdeck

    return steamdeck.detected()


def _runner_holding(
    profile: Mapping[str, Any], by_resolved: Mapping[str, list[str]]
) -> Path | None:
    """The installed runner a profile's ``wine_binary`` lives in, or ``None``.

    A custom Wine inside a runner tree (``…/dwproton-11.0-15/files/bin/wine``) needs that runner
    just as a profile that names it does.
    """
    wine = str(profile_value(profile, "wine_binary") or "").strip()
    if not wine:
        return None
    try:
        resolved = Path(wine).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    for parent in resolved.parents:
        if str(parent) in by_resolved:
            return parent
    return None


def unused_old_runners(profiles: Mapping[str, Mapping[str, Any]]) -> list[Path]:
    """Nadare-installed runners no profile uses, leaving the recommended builds alone.

    These are safe to delete: nothing needs them, and the recommended (tested)
    build is kept so no game has to download it again.
    """
    usage = runner_usage(profiles)
    return sorted(
        Path(key) for key, users in usage.items() if not users and not is_recommended(key)
    )


def _wanted_family(
    profile: Mapping[str, Any], settings: Mapping[str, Any] | None = None
) -> str | None:
    """The runner family a profile's next launch takes from Nadare, or ``None``.

    Mirrors the launch: a family id names that family; no runner (or ``wine``/``system``/
    ``none``, #1324) on a backend that defaults to the pinned DW-Proton means the default
    family, unless the profile names its own ``wine_binary``. ``settings`` (the global
    config) says whether Steam Deck mode applies, which can make that default GE-Proton.
    """
    value = profile_runner_value(profile)
    if value.lower() in ("wine", "system", "none"):
        value = ""
    if value in RUNNERS:
        return value
    if value:
        return None
    if str(profile_value(profile, "wine_binary") or "").strip():
        return None
    backend = profile.get("backend")
    if backend not in PROTON_DEFAULT_BACKENDS:
        return None
    from . import steamdeck

    return default_family(backend, deck_mode=steamdeck.applies(settings or {}, backend))


def prefetch_families(
    profiles: Mapping[str, Mapping[str, Any]], *, settings: Mapping[str, Any] | None = None
) -> list[str]:
    """Families whose tested pin a game will need at its next Play but is not installed (#1425).

    Only after a pin bump (an older build of the family is installed): a fresh setup still
    fetches its runner at install time, never as a surprise download at start-up.
    """
    wanted: list[str] = []
    for profile in profiles.values():
        family = _wanted_family(profile, settings)
        if family and family not in wanted:
            wanted.append(family)
    return [
        family
        for family in wanted
        if pinned_tag(family)
        and installed_pinned(family) is None
        and installed_family(family) is not None
    ]


def prefetch(
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    on_change: Callable[[list[Any]], None] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> list[Path]:
    """Download the pins :func:`prefetch_families` names; return the new runner folders.

    A failure is logged and skipped: the launch still fetches the runner itself.
    ``on_change`` receives the signed pin changes once (an empty list when none), for
    the caller's UI.
    """
    from . import runnerindex

    changes = runnerindex.refresh()
    if on_change is not None:
        on_change(changes)
    got: list[Path] = []
    for family in prefetch_families(profiles, settings=settings):
        try:
            got.append(ensure_pinned(family, emit=emit, cancel=cancel))
        except (RunnerError, download.DownloadError, OSError) as exc:
            log.warning("background fetch of the %s runner failed: %s", family, exc)
    return got


def remove(runner_id_or_path: str | os.PathLike[str]) -> bool:
    """Remove an Nadare-installed runner by id or path. Returns True if removed."""
    root = paths.runners_dir().resolve()
    candidate = Path(runner_id_or_path).expanduser()
    # A dot or dot-dot component names somewhere else (``..`` is the folder that holds the
    # runners, profiles and saves): never a runner. ``Path`` drops a lone ``.``, so an empty
    # name is refused with the rest.
    if not candidate.name or ".." in candidate.parts or "." in str(runner_id_or_path).split("/"):
        return False
    if not candidate.is_absolute():
        candidate = root / str(runner_id_or_path)
    # Judge the entry by where it lives, not by where it points: resolve only its
    # parent, so a symlink inside the runners folder is removed as a link and never
    # takes its target (possibly the recommended build) with it.
    try:
        parent = candidate.parent.resolve()
    except OSError:
        return False
    if parent != root and root not in parent.parents:
        return False
    entry = parent / candidate.name
    if entry.is_symlink():
        try:
            entry.unlink()
        except OSError:
            return False
        return True
    if not entry.is_dir():
        return False
    from . import removal  # mount-aware, like Remove (#1481)

    outcome = removal.delete_tree(entry)
    for mount in outcome.mounts:
        log.warning("kept %s: a mounted drive inside a runner folder", mount)
    for path, exc in outcome.leftovers:
        log.warning("could not delete %s: %s", path, exc)
    return not (outcome.mounts or outcome.leftovers or entry.exists())
