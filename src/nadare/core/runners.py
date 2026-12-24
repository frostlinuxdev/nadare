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
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import stat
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

from . import (
    atomicfile,
    diskspace,
    download,
    ownerlease,
    paths,
    runner_failures,
    runneruse,
)
from .config import profile_value  # the one reader (#1455 R4-11)
from .directkinds import CATALOG_KINDS
from .events import Cancel, Cancelled, Emitter, Event, emitter

log = logging.getLogger("nadare.runners")

GITHUB_API = "https://api.github.com/repos/{repo}/releases"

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
        ("dwproton-11.0-20", "166747a792e18030c7629d95f0637ee0f07e467e52290cafc858d713d6e5d934"),
        ("dwproton-11.0-20-x86_64.tar.xz", 353132780),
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


class RunnerInUse(RunnerError):
    """The runner's files cannot be replaced now: a game or a tool runs on them."""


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
        return _looks_like_runner(Path(os.path.expanduser(path)))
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
    """The runners Nadare offers and picks from: its own downloads only.

    Steam's builds are not offered or used (#2242): Valve's Proton cannot start in the Sandbox
    until Steam has run it once (#2240), and none of them is checked by Nadare. A folder the
    player names is still honoured (see :func:`profile_runner_value`).
    """
    return _unique(nadare_runners())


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
        return atomicfile.read_regular_text(path, max_bytes=limit, errors="replace")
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
    candidate = Path(os.path.expanduser(text))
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


def _resolved(path: Path) -> str:
    try:
        return str(path.resolve())
    except (OSError, RuntimeError):
        return str(path)


def runner_source(runner: str | os.PathLike[str]) -> str:
    """Where a runner comes from: ``"nadare"`` (Nadare's own download, checked by Nadare),
    ``"steam"`` (a Steam or system tool folder, not checked by Nadare) or ``"custom"`` (a folder
    the player named) (#2165)."""
    key = _resolved(Path(os.path.expanduser(runner)))
    if key in {_resolved(p) for p in nadare_runners()}:
        return "nadare"
    if key in {_resolved(p) for p in steam_runners()}:
        return "steam"
    return "custom"


def describe_runner(runner: str | os.PathLike[str]) -> str:
    """``<folder> (<source>)`` for a launch log line: which copy ran and who checked it (#2165)."""
    path = Path(runner)
    return f"{path} ({runner_source(path)})"


def list_runners() -> list[dict[str, Any]]:
    """Metadata for ``nadare runners list``: Nadare-installed runners plus Steam's, which Nadare
    does not use (``source`` says which)."""
    own = {_resolved(p) for p in nadare_runners()}
    rows: list[dict[str, Any]] = []
    for path in _unique(nadare_runners() + steam_runners()):
        rows.append(
            {
                "name": path.name,
                "path": str(path),
                "version": runner_version(path),
                "source": "nadare" if _resolved(path) in own else "steam",
                "tested": False,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# GitHub release resolution
# ---------------------------------------------------------------------------
# What a GitHub fetch can really raise: HTTP/URL failures (DownloadError), socket and
# timeout errors (OSError), a cut-off reply (HTTPException) and bad JSON or text
# (ValueError). Cancelled and programming errors pass through untouched.
_FETCH_ERRORS = (download.DownloadError, OSError, http.client.HTTPException, ValueError)


def _release(
    spec: RunnerSpec, tag: str | None, *, timeout: int = 30, cancel: Cancel | None = None
) -> dict[str, Any]:
    url = GITHUB_API.format(repo=spec.repo) + (f"/tags/{tag}" if tag else "/latest")
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("NADARE_GITHUB_TOKEN", "").strip()
    try:
        if token:
            try:
                rel = download.fetch_json(
                    url,
                    headers={**headers, "Authorization": f"Bearer {token}"},
                    timeout=timeout,
                    cancel=cancel,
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
                rel = download.fetch_json(url, headers=headers, timeout=timeout, cancel=cancel)
        else:
            rel = download.fetch_json(url, headers=headers, timeout=timeout, cancel=cancel)
    except _FETCH_ERRORS as exc:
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
_LATEST_DISK_CACHE = "runner-latest.json"


def _latest_cache_path() -> Path:
    return paths.cache_dir() / _LATEST_DISK_CACHE


def _read_latest_disk(repo: str, wall_now: float) -> tuple[bool, dict[str, Any] | None]:
    try:
        data = json.loads(_latest_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None
    if not isinstance(data, dict):
        return False, None
    entry = data.get(repo)
    if not isinstance(entry, dict) or "payload" not in entry:
        return False, None
    at = entry.get("at")
    if (
        not isinstance(at, (int, float))
        or isinstance(at, bool)
        or not (0 <= wall_now - at < RELEASE_CACHE_SECONDS)
    ):
        return False, None
    payload = entry["payload"]
    if payload is None:
        return True, None
    if isinstance(payload, dict) and isinstance(payload.get("tag"), str):
        return True, {"tag": payload["tag"], "published_at": payload.get("published_at")}
    return False, None


def _write_latest_disk(repo: str, wall_now: float, payload: dict[str, Any] | None) -> None:
    path = _latest_cache_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        data = raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        data = {}
    data[repo] = {"at": wall_now, "payload": payload}
    try:
        atomicfile.write(path, json.dumps(data, sort_keys=True), make_parent=True)
    except OSError:
        log.debug("could not write runner latest-release cache", exc_info=True)


def _latest_release(spec: RunnerSpec, *, now: float | None = None) -> dict[str, Any] | None:
    """Latest upstream release for ``spec``, cached in memory and on disk for six hours.

    Returns ``None`` (also cached) when the network or API is unavailable, so
    an offline doctor run reports "unknown" instead of hanging.  The cache is
    locked: ``runner_info`` may be called from UI/doctor threads (L5).
    """
    stamp = time.monotonic() if now is None else now
    wall_now = time.time() if now is None else now
    with _LATEST_LOCK:
        cached = _LATEST_CACHE.get(spec.repo)
        if cached is not None and 0 <= stamp - cached[0] < RELEASE_CACHE_SECONDS:
            return cached[1]
        hit, disk_payload = _read_latest_disk(spec.repo, wall_now)
        if hit:
            _LATEST_CACHE[spec.repo] = (stamp, disk_payload)
            return disk_payload
    payload: dict[str, Any] | None
    try:
        rel = _release(spec, None)
        payload = {"tag": rel["tag"], "published_at": rel.get("published_at")}
    except RunnerError:
        payload = None
    with _LATEST_LOCK:
        _LATEST_CACHE[spec.repo] = (stamp, payload)
        _write_latest_disk(spec.repo, wall_now, payload)
    return payload


def clear_release_cache() -> None:
    """Drop the cached upstream release lookups (tests, or a forced refresh)."""
    with _LATEST_LOCK:
        _LATEST_CACHE.clear()
        try:
            _latest_cache_path().unlink(missing_ok=True)
        except OSError:
            pass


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
    return bool(tag) and _is_pin_folder(Path(str(runner)).name, str(tag))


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
    if tag and older_than(Path(str(runner)).name, tag):
        return "older"
    return "untested"


def older_than(name: str, tag: str) -> bool:
    """True when the build folder ``name`` has a lower version than the release ``tag``."""
    mine, other = _name_numbers(name), _name_numbers(tag)
    return bool(mine and other and mine < other)


def installed_pinned(
    family: str = DEFAULT_FAMILY, *, pin: RunnerSpec | None = None
) -> Path | None:
    """Nadare's own installed copy of ``family``'s pinned release, or ``None``.

    Only Nadare's folder counts: its download proved the release by sha256 and carries a file
    manifest. A copy of the same tag in a Steam tool folder was never checked by Nadare, so it
    is not the pin; the pin is downloaded instead (#2165). Steam's builds run only when the
    player picks one, or as the offline stand-in (:func:`fallback_build`). ``pin`` is one game's
    own build of the family (:mod:`gamerunner`, #2609), looked for instead.
    """
    tag = pin.tested[0] if pin and pin.tested else pinned_tag(family)
    if not tag:
        return None
    for path in nadare_runners():
        if runner_family(path) != family or not _is_pin_folder(path.name, tag):
            continue
        # Our downloads proved the release by sha256, but files can go missing later.
        if _own_copy_intact(path):
            return path
    return None


#: In a verified download whose layout lacks files we expect (a newer upstream layout): the
#: files that were absent then. Only more missing files than that count as damage (#1735).
_LAYOUT_NOTE = ".nadare-accepted-layout"

#: Every installed regular file's relative path, size and sha256, written at pinned install (#2162).
FILE_MANIFEST = ".nadare-files.json"
_FILE_MANIFEST_MAX_BYTES = 32 * 1024 * 1024
_HASH_CHUNK = 65536
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_METADATA_FILES = frozenset({FILE_MANIFEST, _LAYOUT_NOTE, ownerlease.MARKER})


def _safe_relpath(rel: object) -> tuple[str, ...] | None:
    """Split a manifest relative POSIX path; reject absolute paths, traversal and NULs."""
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        return None
    if rel.startswith("/") or rel.endswith("/"):
        return None
    parts = rel.split("/")
    if not all(part and part not in (".", "..") for part in parts):
        return None
    return tuple(parts)


def _hash_fd(fd: int, *, cancel: Cancel | None = None) -> str:
    digest = hashlib.sha256()
    while True:
        if cancel is not None:
            cancel.raise_if_cancelled()
        chunk = os.read(fd, _HASH_CHUNK)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)


def write_file_manifest(runner: Path) -> Path:
    """Record every regular file in ``runner`` (relative path, size, sha256) atomically (#2162)."""
    files: dict[str, dict[str, int | str]] = {}

    def _walk(dir_fd: int, prefix: tuple[str, ...]) -> None:
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                if not prefix and entry.name in _METADATA_FILES:
                    continue
                rel_parts = (*prefix, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    child_fd = os.open(
                        entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
                    )
                    try:
                        _walk(child_fd, rel_parts)
                    finally:
                        os.close(child_fd)
                elif entry.is_file(follow_symlinks=False):
                    fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
                    try:
                        st = os.fstat(fd)
                        if stat.S_ISREG(st.st_mode):
                            files["/".join(rel_parts)] = {
                                "size": st.st_size,
                                "sha256": _hash_fd(fd),
                            }
                    finally:
                        os.close(fd)

    root_fd = os.open(runner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _walk(root_fd, ())
    finally:
        os.close(root_fd)

    payload = json.dumps(
        {"version": 1, "files": dict(sorted(files.items()))},
        separators=(",", ":"),
    )
    target = runner / FILE_MANIFEST
    atomicfile.write(target, payload, mode=0o644)
    return target


def _open_subdir(root_fd: int, parts: tuple[str, ...]) -> int | None:
    """Walk ``parts`` from ``root_fd`` without following any symlink; return the leaf dir fd."""
    cur = root_fd
    for part in parts:
        try:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
        except OSError:
            if cur != root_fd:
                os.close(cur)
            return None
        if cur != root_fd:
            os.close(cur)
        cur = nxt
    return cur


def verify_runner(
    runner: Path, *, full: bool = False, cancel: Cancel | None = None
) -> tuple[str, ...]:
    """Check ``runner`` against its install manifest (#2162).

    ``full=False`` checks missing files and sizes; ``full=True`` also checks sha256.
    Never follows symlinks or reads outside ``runner``. A runner installed without a
    manifest returns ``()`` (not treated as damaged).
    """
    try:
        root_fd = os.open(runner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return (FILE_MANIFEST,)
    try:
        try:
            mfd = os.open(FILE_MANIFEST, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd)
        except FileNotFoundError:
            return ()
        except OSError:
            return (FILE_MANIFEST,)
        try:
            mst = os.fstat(mfd)
            if not stat.S_ISREG(mst.st_mode) or mst.st_size > _FILE_MANIFEST_MAX_BYTES:
                return (FILE_MANIFEST,)
            with os.fdopen(mfd, "rb") as handle:
                mfd = -1
                raw = handle.read(_FILE_MANIFEST_MAX_BYTES + 1)
        except OSError:
            return (FILE_MANIFEST,)
        finally:
            if mfd >= 0:
                os.close(mfd)
        if len(raw) > _FILE_MANIFEST_MAX_BYTES:
            return (FILE_MANIFEST,)
        try:
            doc = json.loads(raw)
        except (ValueError, UnicodeError):
            return (FILE_MANIFEST,)
        if (
            not isinstance(doc, dict)
            or doc.get("version") != 1
            or not isinstance(doc.get("files"), dict)
        ):
            return (FILE_MANIFEST,)

        bad: list[str] = []
        by_dir: dict[tuple[str, ...], list[tuple[str, str, int, str]]] = {}
        for rel, meta in doc["files"].items():
            parts = _safe_relpath(rel)
            if parts is None or not isinstance(meta, dict):
                bad.append(str(rel))
                continue
            size = meta.get("size")
            digest = meta.get("sha256")
            if (
                type(size) is not int
                or size < 0
                or not isinstance(digest, str)
                or not _SHA256_RE.fullmatch(digest.lower())
            ):
                bad.append(rel)
                continue
            by_dir.setdefault(parts[:-1], []).append((rel, parts[-1], size, digest.lower()))

        for parent_parts, items in by_dir.items():
            parent_fd = _open_subdir(root_fd, parent_parts) if parent_parts else root_fd
            if parent_fd is None:
                bad.extend(rel for rel, *_ in items)
                continue
            try:
                for rel, leaf, expected_size, expected_sha256 in items:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    if not full:
                        try:
                            st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                        except OSError:
                            bad.append(rel)
                            continue
                        if not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
                            bad.append(rel)
                    else:
                        try:
                            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
                        except OSError:
                            bad.append(rel)
                            continue
                        try:
                            st = os.fstat(fd)
                            if not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
                                bad.append(rel)
                                continue
                            if _hash_fd(fd, cancel=cancel) != expected_sha256:
                                bad.append(rel)
                        except OSError:
                            bad.append(rel)
                        finally:
                            os.close(fd)
            finally:
                if parent_fd != root_fd:
                    os.close(parent_fd)
        return tuple(sorted(bad))
    finally:
        os.close(root_fd)


def _runner_keys(runner: Path) -> tuple[str, ...]:
    """Names under which :mod:`runner_failures` may have recorded ``runner``."""
    words = runner_version(runner).split()
    primary = words[-1] if words else runner.name
    keys = [primary]
    if runner.name not in keys:
        keys.append(runner.name)
    return tuple(k for k in keys if k)


def needs_full_check(runner: Path) -> bool:
    """True when a startup crash or repeated failure asked for a one-time sha256 check (#2162)."""
    return any(runner_failures.needs_verify(key) for key in _runner_keys(runner))


def needs_reinstall(runner: Path) -> bool:
    """True when the player asked from a crash box to download ``runner`` again (#2161)."""
    return any(runner_failures.reinstall_requested(key) for key in _runner_keys(runner))


def _mark_full_check_done(runner: Path) -> None:
    for key in _runner_keys(runner):
        runner_failures.mark_verified(key)


def mark_full_check_done(runner: Path) -> None:
    """Record that ``runner`` passed its one-time full file check (#2162)."""
    _mark_full_check_done(runner)


def _clear_runner_failures(runner: Path) -> None:
    for key in _runner_keys(runner):
        runner_failures.clear_runner(key)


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
    suffix. ``…-11.0-19-x86_64_v3`` or ``…-11.0-19-custom`` is another build (``matches_tag``
    alone accepted them)."""
    pattern = r"(?<![0-9A-Za-z])" + re.escape(tag) + r"(?:[-_.](?:x86_64|amd64))?"
    return re.search(pattern + r"\Z", name, re.IGNORECASE) is not None


def _missing_core_files(path: Path) -> tuple[str, ...]:
    """Wine's required files, checked in Nadare's own downloads.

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


def launch_facts(
    proton: str | os.PathLike[str] | None,
    *,
    wine: str | None = None,
    pin: RunnerSpec | None = None,
) -> dict:
    """What a launch ran on, for the game page (#1732): the runner's name, whether it is the
    recommended build (the one :func:`installed_pinned` picks), and the default's tag.

    ``proton`` is the Proton tree used, or ``None`` for plain Wine (``wine`` names its binary).
    ``pin`` is the game's own build, when it has one (#2609).
    """
    default = pin.tested[0] if pin and pin.tested else pinned_tag(DEFAULT_FAMILY) or DEFAULT_FAMILY
    if proton is None:
        name = f"Wine ({wine})" if wine else "system Wine"
        return {"runner": name, "runner_recommended": False, "runner_default": default}
    path = Path(proton)
    words = runner_version(path).split()
    name = words[-1] if words else path.name
    family = runner_family(path)
    if pin is not None and pin.id == family:
        pinned = installed_pinned(family, pin=pin)
    else:
        pinned = installed_pinned(family) if family else None
    try:
        recommended = pinned is not None and pinned.resolve() == path.resolve()
    except OSError:
        recommended = False
    return {"runner": name, "runner_recommended": recommended, "runner_default": default}


def runner_log_line(
    proton: str | os.PathLike[str] | None, *, wine: str | None = None, name: str | None = None
) -> str:
    """The launch log's runner line: ``runner: <name> from <folder> (<source>)`` (#2165).

    The run log keeps only the message, so the folder used and who checked it (see
    :func:`runner_source`) go in the text. ``name`` overrides the build name; plain Wine
    (``proton`` is ``None``) is named as :func:`launch_facts` names it.
    """
    line = f"runner: {name or launch_facts(proton, wine=wine)['runner']}"
    return f"{line} from {describe_runner(proton)}" if proton else line


def installed_family(family: str) -> Path | None:
    """The newest build of ``family`` in Nadare's own folder, pinned or not, or ``None``.

    This is the first build CZN falls back to when the pinned release cannot be downloaded,
    so cleanup must treat it as in use too. A Steam copy is not Nadare's and never counts
    here (#2165).
    """
    candidates = [p for p in nadare_runners() if runner_family(p) == family]
    return max(candidates, key=_runner_rank) if candidates else None


def fallback_build(family: str) -> Path | None:
    """The build that stands in when ``family``'s pin cannot be downloaded (offline, GitHub
    down): Nadare's newest whole build of the family, never a Steam one (#2242).

    The caller says so with the untested notice naming the folder.
    """
    whole = [p for p in nadare_runners() if runner_family(p) == family and _own_copy_intact(p)]
    return max(whole, key=_runner_rank) if whole else None


def repair_must_wait(runner: Path, emit: Emitter) -> bool:
    """Whether ``runner`` is due for a new copy but another game runs on it.

    The new copy replaces the files that game still loads from. The repair stays due, so the
    next start with nothing else on the runner does it.
    """
    if not runneruse.in_use(runner):
        return False
    emit(Event("log", f"runner {runner.name} needs to be downloaded again, but another game or "
               "tool is using it; using it as it is until that one is closed"))
    return True


def ensure_pinned(
    family: str = DEFAULT_FAMILY,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    pin: RunnerSpec | None = None,
) -> Path:
    """The pinned release of ``family``: reuse an installed copy, else download it once.

    ``pin`` is one game's own build of the family, used instead (#2609).
    """
    say = emitter(emit)
    own: dict[str, Any] = {"pin": pin} if pin is not None else {}
    found = installed_pinned(family, **own)
    force = False
    if found is not None and found in set(nadare_runners()) and needs_reinstall(found):
        if repair_must_wait(found, say):
            return found
        # Asked for from the crash box (#2161): the files may match the manifest and still
        # not be what was loaded, so download it again without checking first.
        say(Event("log", f"runner {found.name}: downloading it again, as asked after a crash"))
        force = True
    elif found is not None:
        if not (found in set(nadare_runners()) and needs_full_check(found)):
            return found
        say(Event("step", "Checking runner files…"))
        bad = verify_runner(found, full=True, cancel=cancel)
        if not bad:
            _mark_full_check_done(found)
            return found
        # Damaged: the check stays due until a new copy is in place, so a failed download
        # is retried at the next launch (#2260). A finished install clears the record.
        shown = ", ".join(bad[:3])
        if len(bad) > 3:
            shown += f" (+{len(bad) - 3} more)"
        if repair_must_wait(found, say):
            return found
        say(Event("log", f"runner {found.name} failed file check ({shown}); downloading it again"))
        force = True
    else:
        tag = pin.tested[0] if pin and pin.tested else pinned_tag(family)
        for path in nadare_runners():
            if runner_family(path) == family and tag and _is_pin_folder(path.name, tag):
                missing = _missing_core_files(path)
                if missing:
                    say(Event("log", f"runner {path.name} is missing files {', '.join(missing)}; "
                              "downloading it again"))
    if force:
        found = install(family, latest=False, emit=emit, cancel=cancel, force=True, **own)
    else:
        found = install(family, latest=False, emit=emit, cancel=cancel, **own)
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


def github_asset_host_allowed(url: str) -> bool:
    """True when ``url`` is an ``https`` GitHub-controlled asset location.

    Used as the per-hop ``redirect_allowed`` callback so the ``.sha512sum``
    trust anchor cannot be redirected off GitHub (NV-2).
    """
    return download.github_release_allowed(
        url, extra_hosts=("codeload.github.com", "github-releases.githubusercontent.com")
    )


def _published_sha512(sum_asset: Mapping[str, Any], *, cancel: Cancel | None = None) -> str:
    url = str(sum_asset.get("browser_download_url") or "")
    if not url:
        raise RunnerError("release has no .sha512sum asset")
    # The sum URL comes from the same JSON as the artifact, so pin it to a
    # GitHub-controlled host rather than trusting an arbitrary redirect target (L6);
    # every redirect hop must stay on that host too (NV-2).
    if not github_asset_host_allowed(url):
        raise RunnerError(f"refusing .sha512sum from untrusted host: {url}")
    try:
        text = download.http_get(
            url, timeout=30, redirect_allowed=github_asset_host_allowed, cancel=cancel
        ).decode("utf-8", "replace")
    except _FETCH_ERRORS as exc:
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
    force: bool = False,
    pin: RunnerSpec | None = None,
) -> Path:
    """Download, verify and extract one runner. Returns its directory.

    ``pin`` is one game's own build, installed instead of the family's pin (#2609).
    """
    say = emitter(emit)
    spec = pin or _spec(runner_id)
    if not latest and spec.tested is None:
        raise RunnerError(f"{spec.name} has no tested release yet; use latest=True")
    tag, pinned = (None, None) if latest else spec.tested

    use_pin = not latest and spec.pinned_asset is not None
    rel = _pinned_release(spec) if use_pin else _release(spec, tag, cancel=cancel)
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
            expected_sha512 = _published_sha512(rel["sum"], cancel=cancel)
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
    if not github_asset_host_allowed(tar_url):
        raise RunnerError(f"refusing runner tarball from untrusted host: {tar_url}")

    # Two installs of the same runner must not share (and unlink) one cache file:
    # serialise them on a per-asset lock. The loser then finds the runner installed.
    with _asset_lock(cache, str(tar["name"])):
        own: dict[str, Any] = {"pin": pin} if pin is not None else {}
        found = None if force or latest else installed_pinned(runner_id, **own)
        if found is not None:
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
            redirect_allowed=github_asset_host_allowed,
        )

        try:
            dest = _extract(result.path, cancel=cancel, emit=say)
        except (Cancelled, RunnerInUse):
            # Keep the verified tarball: _reuse_verified takes it on the retry (audit 11-30).
            raise
        except BaseException:
            _drop(result.path)
            raise
        _drop(result.path)
        if not latest and dest.is_dir():
            write_file_manifest(dest)
            _clear_runner_failures(dest)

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


def _swap_in(new: Path, dest: Path, leases: list[ownerlease.Lease]) -> None:
    """Put the unpacked runner ``new`` at ``dest``; the leases it takes go into ``leases``."""
    # Never delete the working install before the replacement is in place
    # (M4): move the old tree aside, swap the new one in, and only then
    # remove the old copy. If the swap fails, restore the old tree.
    stale: Path | None = None
    if dest.exists():
        stale = dest.parent / f".{dest.name}.old-{uuid.uuid4().hex}"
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
        os.replace(new, dest)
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
        with runneruse.alone(dest) as free:
            if dest.exists() and not free:
                raise RunnerInUse(
                    f"a game or a tool is using {dest.name}; close it, then try again"
                )
            _swap_in(tops[0], dest, leases)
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


def _saved_runner(profile: Mapping[str, Any]) -> str:
    value = profile_value(profile, "proton_runner") or profile_value(profile, "runner")
    return str(value).strip() if value not in (None, "") else ""


def is_valve_proton(value: str | os.PathLike[str]) -> bool:
    """Whether ``value`` is Valve's Proton from Steam's ``steamapps/common`` (#2242).

    Judged from the path alone (no folder scan): status polls read the profile's runner.
    """
    text = str(value).strip()
    if os.sep not in text and not text.startswith("~"):
        return False
    path = Path(os.path.expanduser(text))
    if not path.name.startswith("Proton"):
        return False
    parent = _resolved(path.parent)
    return any(parent == _resolved(_expand(base)) for base in STEAM_COMMON_DIRS)


def dropped_steam_runner(profile: Mapping[str, Any]) -> str | None:
    """The folder name of Valve's Proton the profile was saved on, which Nadare no longer uses
    (the game runs on Default instead, #2242); ``None`` otherwise."""
    value = _saved_runner(profile)
    return Path(os.path.expanduser(value)).name if value and is_valve_proton(value) else None


def profile_runner_value(profile: Mapping[str, Any]) -> str:
    """The profile's runner setting, top level or ``extra``, as the backends read it.

    Valve's Proton reads as unset, so the game runs on Default and the next Settings save drops
    it (#2242).
    """
    value = _saved_runner(profile)
    return "" if value and is_valve_proton(value) else value


def _named_build(profile: Mapping[str, Any]) -> str | None:
    """The one runner build a profile is fixed to (its folder name), or ``None`` when it follows a
    pin, an alias or nothing a family can be read from."""
    value = profile_runner_value(profile)
    if value and value.lower() not in ("wine", "system", "none", "latest", "auto"):
        if value in RUNNERS:
            return None  # a family id follows that family's pin
        return Path(os.path.expanduser(value)).name or None
    wine = str(profile_value(profile, "wine_binary") or "").strip()
    if wine:
        # A custom Wine inside a runner tree (``…/dwproton-11.0-15/files/bin/wine``).
        for parent in Path(os.path.expanduser(wine)).parents:
            if runner_family(parent.name):
                return parent.name
    return None


def behind_pin(profile: Mapping[str, Any]) -> tuple[str, str] | None:
    """``(build, pin)`` when a profile fixed to one build is older than its family's pin (#1595).

    A profile that follows the pin (no runner, a family id, ``latest``) gets new builds on its
    own; one that names a build, or a ``wine_binary`` inside one, stays put and can fall behind.
    """
    from . import gamerunner

    build = _named_build(profile)
    family = runner_family(build) if build else None
    if not build or not family:
        return None
    own = gamerunner.spec_for(profile, family)  # the build this one game is tested on (#2609)
    if own is not None and own.tested is not None:
        return (build, own.tested[0]) if older_than(build, own.tested[0]) else None
    tag = pinned_tag(family)
    return (build, tag) if tag and standing(build) == "older" else None


def runner_usage(profiles: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """Which profiles use which Nadare-installed runner (path -> profile names).

    A profile uses a runner when it names it by path or folder, by family id
    (``dwproton`` means that family's pinned build), by ``latest``/``auto``, or
    names nothing on a backend that defaults to the pinned DW-Proton. Steam games
    that Nadare's Set up put on a runner count too.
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

    from . import gamerunner

    for name, profile in profiles.items():
        value = profile_runner_value(profile)
        if value.lower() in ("wine", "system", "none"):
            value = ""  # these words mean the default runner (#1324): that runner is in use
        targets: list[Path | None] = []
        if not value:
            backend = profile.get("backend")
            if backend in PROTON_DEFAULT_BACKENDS:
                family = default_family(backend)
                targets.append(installed_pinned(family))
                targets.append(gamerunner.installed_for_kind(backend, family))  # #2609
                # Steam Deck mode may run it on GE-Proton; the setting is not known here, so
                # the GE pin counts too and never looks free while this game could need it.
                if backend in _deck_kinds() and _on_a_deck():
                    family = default_family(backend, deck_mode=True)
                    targets.append(installed_pinned(family))
                    targets.append(gamerunner.installed_for_kind(backend, family))
        elif value in RUNNERS:
            # When the pin is not installed, CZN launches with the newest installed
            # build of that family instead: keep that fallback as well.
            targets.append(
                installed_pinned(value) or fallback_build(value) or installed_family(value)
            )
            targets.append(gamerunner.installed_for_kind(profile.get("backend"), value))
        elif value in ("latest", "auto"):
            try:
                targets.append(resolve_runner(value))
            except RunnerError:
                pass
        elif value.lower() not in ("wine", "system", "none"):
            candidate = Path(os.path.expanduser(value))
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
    from . import steamglue  # it imports this module

    for aliases in by_resolved.values():
        found = [user for alias in aliases for user in steamglue.runner_users(Path(alias))]
        users = list(dict.fromkeys(found))
        for alias in aliases:
            usage[alias].extend(users)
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
        resolved = Path(os.path.expanduser(wine)).resolve()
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
    from . import gamerunner

    wanted: list[str] = []
    for profile in profiles.values():
        family = _wanted_family(profile, settings)
        # A game with its own build does not need the family's (:func:`gamerunner.prefetch_specs`).
        if family and family not in wanted and gamerunner.spec_for(profile, family) is None:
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
    """Download the pins :func:`prefetch_families` and :func:`gamerunner.prefetch_specs` name;
    return the new runner folders.

    A failure is logged and skipped: the launch still fetches the runner itself.
    ``on_change`` receives the signed pin changes once (an empty list when none), for
    the caller's UI.
    """
    from . import gamerunner, runnerindex

    changes = runnerindex.refresh()
    if on_change is not None:
        on_change(changes)
    got: list[Path] = []
    for family in prefetch_families(profiles, settings=settings):
        try:
            got.append(ensure_pinned(family, emit=emit, cancel=cancel))
        except (RunnerError, download.DownloadError, OSError) as exc:
            log.warning("background fetch of the %s runner failed: %s", family, exc)
    for spec in gamerunner.prefetch_specs(profiles, settings=settings):
        try:
            got.append(ensure_pinned(spec.id, emit=emit, cancel=cancel, pin=spec))
        except (RunnerError, download.DownloadError, OSError) as exc:
            log.warning("background fetch of a game's %s runner failed: %s", spec.id, exc)
    return got


def remove(runner_id_or_path: str | os.PathLike[str]) -> bool:
    """Remove an Nadare-installed runner by id or path. Returns True if removed.

    One that a running game uses is kept, whatever the settings say.
    """
    root = paths.runners_dir().resolve()
    candidate = Path(os.path.expanduser(runner_id_or_path))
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
    with runneruse.alone(entry) as free:
        if not free:
            log.info("kept the runner %s: a game or a tool is using it", entry.name)
            return False
        return _remove_entry(entry)


def _remove_entry(entry: Path) -> bool:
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
