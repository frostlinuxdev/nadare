# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Third-party patch tools the user chooses to run (CPDD's and torikushiii's patchers).

Unlike :mod:`nadare.core.patchspecs` overlays, nothing here is pinned or mirrored: the tool is
fetched fresh from its author's own release page, checked against the release's checksum file,
run inside the game's prefix after the user's explicit consent, and Nadare only records which
game files it changed. Nadare never bundles, hosts or indexes the tool or its data.

Undo is the tool's own (CPDD's Restore Japanese, torikushiii's ``--cli restore``, from the
originals they keep): Repair files does not know every file the tool rewrites. A ``marker``
file the tool always changes tells Nadare whether the patch is on: when the marker has its
pre-patch bytes again, it is off.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import atomicfile, download, feedcache, gameversion, paths, updatecheck
from .diskspace import human_size
from .events import Event

log = logging.getLogger(__name__)

STATE_DIR = ".nadare-external"
STATE_NAME = "state.json"
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_SUMS_RE = re.compile(r"^([0-9A-Za-z]+)\s+\*?(.+?)\s*$")
_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class ExternalToolError(RuntimeError):
    """The tool could not be fetched, run or recorded; the plain-language reason."""


class ReleaseLookupError(ExternalToolError):
    """GitHub could not be asked for the newest release (offline, DNS, rate limit)."""


class RateLimitError(ReleaseLookupError):
    """GitHub's anonymous hourly API limit for this internet address is used up (#2329)."""

    def __init__(self, message: str, *, reset_at: float | None = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at


#: Cached release list per tool, under ``paths.cache_dir() / "external" / tool.id`` (#2329).
RELEASES_CACHE_NAME = "releases.json"
#: How long a good release list is reused without asking the GitHub API again.
RELEASES_FRESH_SECONDS = 15 * 60
#: How long to leave the GitHub API alone after a failure (capped at 1 h for rate limits).
RELEASES_BACKOFF_SECONDS = 15 * 60
_MAX_BACKOFF_SECONDS = 3600


#: A tool that exits non-zero this soon after its command started, changed no game file and
#: left its patch as it was, crashed at start rather than failing later (#2131). CPDD's bad
#: 0.6.22/0.6.23 releases die about 4 s in; a real session lasts minutes, so 60 s separates
#: the two without waiting on a slow start.
CRASH_AT_START_SECONDS = 60.0


class ExternalToolCrashedAtStart(ExternalToolError):
    """The tool exited non-zero right after starting, changing nothing: try an older release.

    ``tag`` and ``code`` let the caller record the version and say which one it tried next
    (#2131). The message is the same as a late exit without changes, so callers that do not
    fall back still show today's words.
    """

    def __init__(self, message: str, *, tag: str, code: int) -> None:
        super().__init__(message)
        self.tag = tag
        self.code = code


class ExternalToolUnchanged(ExternalToolError):
    """The tool exited normally without changing a game file (the player closed it).

    ``record`` is the patch still in place from an earlier run, or ``None`` when there is none.
    """

    def __init__(self, message: str, record: ExternalRecord | None) -> None:
        super().__init__(message)
        self.record = record


@dataclass(frozen=True)
class ExternalTool:
    id: str
    title: str
    short: str
    kind: str
    repo: str
    tag_prefix: str
    exe_asset: str
    sums_asset: str
    #: Folders and single files (relative to the game root) whose changes are recorded.
    scan_paths: tuple[str, ...]
    notice: str = ""
    #: Where in the Wine prefix the tool expects the game (it refuses other drives); empty
    #: when it takes any folder.
    prefix_path: str = ""
    #: The official launcher's ``game-launcher-config.json`` minus ``version``, for a tool
    #: that reads it; ``None`` when the tool does not.
    launcher_config: dict[str, Any] | None = None
    #: A file the tool always changes while its patch is on (relative to the game root);
    #: back to the bytes it had before the first run means the tool undid its patch.
    marker: str = ""
    #: How the player undoes the tool's edits, as a sentence start ("... to undo it").
    undo_hint: str = "Use Repair files"
    #: What to say when only some changed files still carry the tool's bytes (a game update
    #: replaced the rest); empty for the generic "Partly changed ..." line.
    partial_hint: str = ""
    #: The release asset is a zip (``{tag}`` is filled in) holding ``exe_asset``, checked
    #: against the sha256 GitHub publishes for the asset; ``sums_asset`` is then unused.
    zip_asset: str = ""
    #: The tool runs without a window: ``--cli status|install|restore --game DIR --log FILE``
    #: (torikushiii's patcher); Nadare reads the result from the log.
    headless: bool = False
    #: The site's how-to for this game's Language row (picking, switching, after an update);
    #: empty: the row shows no guide link.
    guide_url: str = ""
    #: Native 64-bit Windows DLL stems (e.g. ``"d3dcompiler_47"``) placed beside the exe and
    #: merged as ``<name>=n,b`` into ``WINEDLLOVERRIDES`` for this tool only (#2131).
    native_dlls: tuple[str, ...] = ()


@dataclass(frozen=True)
class Release:
    tag: str
    exe_url: str
    sums_url: str
    #: The asset's sha256 as GitHub publishes it (a zip tool); empty for a sums-file tool.
    sha256: str = ""


@dataclass(frozen=True)
class ExternalRecord:
    tool_id: str
    tag: str
    exe_sha256: str
    game_build: str | None
    files: dict[str, str] = field(default_factory=dict)
    #: The marker's sha256 before the tool first ran; ``None`` when there was no marker.
    marker_sha256: str | None = None
    #: False when the run stopped part way (a headless patcher failed after some files):
    #: the files below are the tool's, but others it patches are not, so the state is partial.
    complete: bool = True
    #: Pre-patch markers from before game updates (newest first, at most 4): a restore may put
    #: one of these back instead of ``marker_sha256`` (Neon review6, 12-01).
    earlier_markers: tuple[str, ...] = ()
    #: Relative paths in ``files`` that did not exist before the tool ran (created by it, #2066).
    created: tuple[str, ...] = ()
    #: Size, mtime_ns and observed digest. Keep the expected patch bytes in files (#2585).
    stamps: dict[str, tuple[int, int, str]] = field(default_factory=dict)


#: The site's Azur Promilia how-to: picking a translation, switching, after a game update (b29).
LANGUAGE_GUIDE_URL = "https://nadare.app/azur-promilia"

CPDD_EN = ExternalTool(
    id="cpdd-en",
    title="Azur Promilia English by CPDD (third party)",
    short="CPDD",
    kind="azurpromilia-jp-yostar",
    repo="Lani27/azur-promilia-english-patch",
    tag_prefix="patcher-v",
    exe_asset="AzurPromiliaEnglish.exe",
    sums_asset="SHA256SUMS.txt",
    scan_paths=(
        "AzurPromiliaJP_Data/.res",
        "AzurPromiliaJP_Data/StreamingAssets/.res",
        "AzurPromiliaJP_Data/resources.assets",
    ),
    notice=(
        "How it works:\n"
        "1. Nadare downloads CPDD and opens it in its own window.\n"
        "2. In CPDD, choose your language and apply it.\n"
        "3. Close CPDD to come back to Nadare.\n"
        "4. Press Play in Nadare as usual. CPDD does not need to be open.\n"
        "CPDD's own Launch game button works too; Nadare then shows CPDD as open until you "
        "close the game and CPDD.\n\n"
        "Open CPDD again only after a game update (the game page says so), to change the "
        "language, or to undo it with Restore Japanese.\n\n"
        "Nadare offers CPDD for its translation only. CPDD also has mods: Nadare does not "
        "endorse or test them, and cannot help with problems they may or may not cause.\n\n"
        "CPDD is a closed-source Windows program made by someone else. Nadare does not make "
        "it, check what it does or vouch for it. It rewrites the game's files, and whether "
        "the publisher bans that is unknown."
    ),
    prefix_path="drive_c/YostarGames/AZUPRO_JP",
    launcher_config={"name": "AzurPromiliaJP.exe", "params": ["-start=azurpromilia_launcher"]},
    marker="AzurPromiliaJP_Data/resources.assets",
    undo_hint="Open CPDD and choose Restore Japanese",
    partial_hint=(
        "A game update put some Japanese text back. Open CPDD, apply your language again and "
        "close it, then press Play."
    ),
    guide_url=LANGUAGE_GUIDE_URL,
    native_dlls=("d3dcompiler_47",),
)

TORIKUSHIII_EN = ExternalTool(
    id="torikushiii-en",
    title="torikushiii English patcher (third party)",
    short="torikushiii",
    kind="azurpromilia-jp-yostar",
    repo="torikushiii/AzurPromiliaEnglish",
    tag_prefix="v",
    exe_asset="AP-English-Patcher.exe",
    sums_asset="",
    zip_asset="AP-English-Patcher-{tag}.zip",
    headless=True,
    scan_paths=(
        "AzurPromiliaJP_Data/.res",
        "AzurPromiliaJP_Data/StreamingAssets/.res",
    ),
    notice=(
        "torikushiii's English patcher is a Windows program made by someone else (its source "
        "is public, under the MIT licence). Nadare does not make it, check what it does or "
        "vouch for it. It rewrites the game's text files, and whether the publisher bans "
        "that is unknown. Nadare runs it without a window and it keeps its backups in this "
        "game's Wine prefix. To undo it, set Language back to Japanese (original). After a "
        "game update, English comes back once torikushiii publishes a patch for the new "
        "version."
    ),
    undo_hint="Set Language back to Japanese (original)",
    partial_hint=(
        "Verify, Repair or an update put back some of the Japanese files. Apply English "
        "(torikushiii) again, or set Language back to Japanese (original)."
    ),
    guide_url=LANGUAGE_GUIDE_URL,
)

TOOLS: tuple[ExternalTool, ...] = (CPDD_EN, TORIKUSHIII_EN)


def switched_off_in(document: Any) -> dict[str, str]:
    """``{tool id: reason}`` for the known tools ``document`` turns off; others are ignored."""
    from . import notices

    known = {tool.id for tool in TOOLS}
    return {k: v for k, v in notices.tool_switches(document).items() if k in known}


def switched_off() -> dict[str, str]:
    """The tools the index has turned off, with the reason (#2060).

    Read from the last notices feed Nadare fetched (cached; the network is never touched
    here): when the index cannot be reached the cached copy applies, and with no cache every
    tool is on. Undoing a tool's edits (Restore Japanese) is never blocked by this.
    """
    from . import notices

    try:
        document = notices.cached_document()
    except Exception:  # noqa: BLE001 - a broken cache must never stop the Language row
        return {}
    return switched_off_in(document)


def tools_for(kind: str) -> tuple[ExternalTool, ...]:
    return tuple(tool for tool in TOOLS if tool.kind == kind)


def tool_by_id(tool_id: str) -> ExternalTool | None:
    return next((t for t in TOOLS if t.id == tool_id), None)


# --------------------------------------------------------------------------- languages


@dataclass(frozen=True)
class Translation:
    """One language a tool puts into the game, as the Language list shows it (#2054)."""

    #: The language's own name.
    language: str
    tool_id: str
    #: The tool also offers other languages, chosen in its own window (CPDD): the list does
    #: not name them, so a language the tool adds later needs no Nadare release.
    more_languages: bool = False
    #: The entry picked when nothing is applied yet, shown as recommended.
    default: bool = False


#: Every translation on offer, in the order the Language list shows them. The one place the
#: list is kept: the game page, the CLI and the docs read it from here.
TRANSLATIONS: tuple[Translation, ...] = (
    # CPDD is the main English patch; its other languages are picked in CPDD.
    Translation("English", "cpdd-en", more_languages=True, default=True),
    Translation("English", "torikushiii-en"),
)

COMMUNITY_NOTE = (
    "CPDD's languages other than English are community translations: lines not translated "
    "yet show in English."
)


def translations_for(kind: str) -> tuple[Translation, ...]:
    ids = {tool.id for tool in tools_for(kind)}
    return tuple(t for t in TRANSLATIONS if t.tool_id in ids)


# --------------------------------------------------------------------------- notice


#: The profile key holding the external-tool notices this game's player accepted (#2146).
NOTICE_ACK_KEY = "external_notice_ack"


def notice_key(tool: ExternalTool) -> str:
    """``<tool id>@<hash of its notice>``: a changed notice (new steps or risks) is a new tool.

    Nothing about a tool is pinned (the newest release is fetched), so the notice text is what
    says the tool changed in a way the player must read again (#2146).
    """
    digest = hashlib.sha256(tool.notice.encode("utf-8")).hexdigest()[:12]
    return f"{tool.id}@{digest}"


def _acknowledged_notices(data: Any) -> list[str]:
    value = data.get(NOTICE_ACK_KEY) if hasattr(data, "get") else None
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def notice_seen(data: Any, tool: ExternalTool) -> bool:
    """True when this game's player already accepted ``tool``'s current notice (#2146)."""
    return notice_key(tool) in _acknowledged_notices(data)


def acknowledge_notice(data: Any, tool: ExternalTool) -> list[str]:
    """The profile's accepted notices with ``tool``'s current one in place of any older one."""
    kept = [key for key in _acknowledged_notices(data) if key.partition("@")[0] != tool.id]
    return [*kept, notice_key(tool)]


# --------------------------------------------------------------------------- releases


def _version_key(tag: str, prefix: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", tag.removeprefix(prefix)))


def _asset_url(release: dict[str, Any], name: str, tool: ExternalTool) -> str | None:
    wanted = f"https://github.com/{tool.repo}/releases/download/{release.get('tag_name')}/{name}"
    for asset in release.get("assets") or ():
        if (
            isinstance(asset, dict)
            and asset.get("name") == name
            and asset.get("browser_download_url") == wanted
        ):
            return wanted
    return None


def _zip_digest(release: dict[str, Any], tool: ExternalTool) -> tuple[str, str] | None:
    """The zip's URL and the sha256 GitHub publishes for it, or ``None``."""
    name = tool.zip_asset.format(tag=release.get("tag_name"))
    url = _asset_url(release, name, tool)
    if url is None:
        return None
    for asset in release.get("assets") or ():
        if isinstance(asset, dict) and asset.get("name") == name:
            digest = asset.get("digest")
            if isinstance(digest, str) and digest.startswith("sha256:"):
                value = digest.removeprefix("sha256:").lower()
                if _HASH_RE.fullmatch(value):
                    return url, value
    return None


def usable_releases(releases: list[dict[str, Any]], tool: ExternalTool) -> list[Release]:
    """Every published patcher release that carries the exe and its checksum, newest first.

    #2131 needs the older ones too, to step back from a release that crashes at start.
    """
    found: list[tuple[tuple[int, ...], Release]] = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith(tool.tag_prefix):
            continue
        if not _TAG_RE.fullmatch(tag):
            continue
        key = _version_key(tag, tool.tag_prefix)
        if tool.zip_asset:
            found_zip = _zip_digest(rel, tool)
            if found_zip is not None:
                found.append(
                    (key, Release(tag=tag, exe_url=found_zip[0], sums_url="", sha256=found_zip[1]))
                )
            continue
        exe = _asset_url(rel, tool.exe_asset, tool)
        sums = _asset_url(rel, tool.sums_asset, tool)
        if exe is None or sums is None:
            continue
        found.append((key, Release(tag=tag, exe_url=exe, sums_url=sums)))
    found.sort(key=lambda item: item[0], reverse=True)
    return [release for _key, release in found]


def pick_release(releases: list[dict[str, Any]], tool: ExternalTool) -> Release | None:
    """The newest published patcher release that carries the exe and its checksum."""
    usable = usable_releases(releases, tool)
    return usable[0] if usable else None


def parse_sums(text: str, name: str) -> str:
    """The SHA-256 listed for ``name`` in a ``sha256sum``-style file."""
    for line in text.splitlines():
        match = _SUMS_RE.match(line)
        if match and match.group(2) == name:
            digest = match.group(1).lower()
            if _HASH_RE.fullmatch(digest):
                return digest
            raise ExternalToolError(f"the checksum file has a malformed entry for {name}")
    raise ExternalToolError(f"the checksum file does not list {name}")


def _github_only(url: str) -> bool:
    return download.github_release_allowed(url, subdomains=True)


def _default_get_text(url: str) -> str:
    return download.http_get(url, redirect_allowed=_github_only).decode("utf-8", "replace")


def _default_download(
    url: str, dest: Path, expected_sha256: str, *, emit: Any = None, cancel: Any = None
) -> None:
    download.download(
        url,
        dest,
        expected_sha256=expected_sha256,
        resume=False,
        redirect_allowed=_github_only,
        emit=emit,
        cancel=cancel,
    )


def _relabel_progress(tool: ExternalTool, emit: Callable[[Event], None]) -> Callable[[Event], None]:
    """Name the tool in the download's progress lines: "Downloading CPDD… 12 MB / 26 MB" (#2044)."""

    def forward(event: Event) -> None:
        data = event.data or {}
        if event.kind == "progress" and data.get("stage") == "download":
            done, total = int(data.get("done") or 0), int(data.get("total") or 0)
            sizes = f"{human_size(done)} / {human_size(total)}" if total > 0 else human_size(done)
            event = dataclasses.replace(event, message=f"Downloading {tool.short}… {sizes}")
        emit(event)

    return forward


def _parse_reset(headers: Mapping[str, str]) -> float | None:
    raw = (headers.get("x-ratelimit-reset") or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _local_hhmm(reset_at: float | None) -> str:
    if reset_at is None:
        return ""
    try:
        return datetime.fromtimestamp(reset_at).astimezone().strftime("%H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _rate_limit_error(reset_at: float | None) -> RateLimitError:
    hhmm = _local_hhmm(reset_at)
    if hhmm:
        msg = (
            "GitHub's hourly limit for this internet address is used up; "
            f"try again after {hhmm}"
        )
    else:
        msg = "GitHub's hourly limit for this internet address is used up; try again later"
    return RateLimitError(msg, reset_at=reset_at)


def _lookup_error(tool: ExternalTool, exc: Exception) -> ReleaseLookupError:
    if isinstance(exc, download.HTTPStatusError) and exc.status in (403, 429):
        if (exc.headers.get("x-ratelimit-remaining") or "").strip() == "0":
            return _rate_limit_error(_parse_reset(exc.headers))
    return ReleaseLookupError(f"could not look up the latest {tool.short} release: {exc}")


def _backoff_until(now: float, exc: ReleaseLookupError) -> float:
    if isinstance(exc, RateLimitError) and exc.reset_at is not None and exc.reset_at > now:
        return min(exc.reset_at, now + _MAX_BACKOFF_SECONDS)
    return now + RELEASES_BACKOFF_SECONDS


def _in_backoff(entry: dict[str, Any], now: float) -> bool:
    failed_at = entry.get("failed_at")
    until = entry.get("backoff_until")
    return (
        isinstance(failed_at, (int, float))
        and not isinstance(failed_at, bool)
        and isinstance(until, (int, float))
        and not isinstance(until, bool)
        and failed_at <= now < until
        and until - failed_at <= _MAX_BACKOFF_SECONDS + 60
    )


def _serialize_release(release: Release) -> dict[str, str]:
    return {
        "tag": release.tag,
        "exe_url": release.exe_url,
        "sums_url": release.sums_url,
        "sha256": release.sha256,
    }


def _deserialize_releases(raw: Any, tool: ExternalTool) -> list[Release]:
    if not isinstance(raw, list):
        return []
    out: list[Release] = []
    for item in raw:
        if not isinstance(item, dict):
            return []
        tag = item.get("tag")
        exe_url = item.get("exe_url")
        sums_url = item.get("sums_url", "")
        sha = item.get("sha256", "")
        if not _is_version_tag(tool, tag):
            return []
        if not isinstance(exe_url, str) or not _github_only(exe_url):
            return []
        if not isinstance(sums_url, str) or (sums_url and not _github_only(sums_url)):
            return []
        if not isinstance(sha, str) or (sha and not _HASH_RE.fullmatch(sha.lower())):
            return []
        if tool.zip_asset and not sha:
            return []
        if not tool.zip_asset and not (sums_url or sha):
            return []
        out.append(Release(tag=tag, exe_url=exe_url, sums_url=sums_url, sha256=sha.lower()))
    return out


def _read_releases_cache(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_releases_cache(path: Path, entry: dict[str, Any]) -> None:
    try:
        atomicfile.write(
            path, json.dumps(entry, indent=2, sort_keys=True) + "\n", make_parent=True
        )
    except OSError:
        log.debug("could not write %s release cache", path, exc_info=True)


def _releases_cache_path(tool: ExternalTool, cache_dir: Path | None) -> Path:
    folder = cache_dir if cache_dir is not None else (paths.cache_dir() / "external" / tool.id)
    return folder / RELEASES_CACHE_NAME


def _cached_failure_error(tool: ExternalTool, entry: dict[str, Any]) -> ReleaseLookupError:
    if entry.get("rate_limited"):
        reset_at = entry.get("rate_limit_reset")
        if not isinstance(reset_at, (int, float)) or isinstance(reset_at, bool):
            reset_at = None
        return _rate_limit_error(reset_at)
    reason = entry.get("error")
    if isinstance(reason, str) and reason:
        return ReleaseLookupError(reason)
    return ReleaseLookupError(
        f"could not look up the latest {tool.short} release: waiting before retrying"
    )


def _release_from_redirect(
    tool: ExternalTool,
    redirect: Callable[[str], str | None],
) -> Release | None:
    """Build one release from ``releases/latest`` (sums-file tools only, #2329)."""
    if tool.zip_asset or not tool.sums_asset:
        return None
    owner, sep, repo = tool.repo.partition("/")
    if not owner or not sep or not repo:
        return None
    found = updatecheck._github_latest_tag(owner, repo, redirect)
    if found is None:
        return None
    tag = found[0]
    if not _is_version_tag(tool, tag):
        return None
    base = f"https://github.com/{tool.repo}/releases/download/{tag}/"
    return Release(
        tag=tag,
        exe_url=base + tool.exe_asset,
        sums_url=base + tool.sums_asset,
    )


def _releases_from_index(tool: ExternalTool) -> list[Release] | None:
    from . import externalindex

    return externalindex.load_releases(tool)


def fetch_releases(
    tool: ExternalTool,
    *,
    fetch_json: Callable[..., Any] | None = None,
    fetch_conditional: Callable[..., download.JsonResponse] | None = None,
    redirect: Callable[[str], str | None] | None = None,
    index_releases: Callable[[ExternalTool], list[Release] | None] | None = None,
    cache_dir: Path | None = None,
    now: float | None = None,
) -> list[Release]:
    """The usable releases, newest first (the first is what :func:`fetch_release` returns).

    Order of sources (#2329): fresh disk cache (15 min) -> GitHub API with ``If-None-Match``
    (skipped during failure backoff) -> ``releases/latest`` redirect (sums-file tools only)
    -> signed Nadare index document -> raises :class:`ReleaseLookupError` (or
    :class:`RateLimitError`) so the caller may run a verified cached exe offline.
    Passing a custom ``fetch_json`` bypasses the cache and fallbacks (for callers/tests).
    """
    api_url = f"https://api.github.com/repos/{tool.repo}/releases?per_page=30"
    if fetch_json is not None:
        try:
            data = fetch_json(api_url, redirect_allowed=_github_only)
        except (download.DownloadError, OSError, ValueError) as exc:
            raise _lookup_error(tool, exc) from exc
        releases = usable_releases(data if isinstance(data, list) else [], tool)
        if not releases:
            raise ExternalToolError(f"no usable {tool.short} release was found")
        return releases

    moment = time.time() if now is None else now
    cache_path = _releases_cache_path(tool, cache_dir)
    entry = _read_releases_cache(cache_path)
    cached = _deserialize_releases(entry.get("releases"), tool)
    stored_etag = entry.get("etag") if isinstance(entry.get("etag"), str) else ""

    if cached and feedcache.within(entry.get("ok_at"), moment, RELEASES_FRESH_SECONDS):
        log.debug(
            "external %s: using fresh cached release list (%d releases)", tool.id, len(cached)
        )
        return cached

    api_error: ReleaseLookupError | None = None
    if _in_backoff(entry, moment):
        log.debug("external %s: skipping GitHub API during failure backoff", tool.id)
        api_error = _cached_failure_error(tool, entry)
    else:
        cond = fetch_conditional or download.fetch_json_conditional
        try:
            resp = cond(
                api_url,
                etag=stored_etag if cached else "",
                redirect_allowed=_github_only,
            )
        except (download.DownloadError, OSError, ValueError) as exc:
            api_error = _lookup_error(tool, exc)
            _write_releases_cache(
                cache_path,
                {
                    "ok_at": entry.get("ok_at"),
                    "etag": stored_etag,
                    "releases": [_serialize_release(r) for r in cached],
                    "failed_at": moment,
                    "backoff_until": _backoff_until(moment, api_error),
                    "rate_limited": isinstance(api_error, RateLimitError),
                    "rate_limit_reset": (
                        api_error.reset_at if isinstance(api_error, RateLimitError) else None
                    ),
                    "error": str(api_error),
                },
            )
            log.debug("external %s: GitHub API failed (%s); trying fallbacks", tool.id, api_error)
        else:
            if resp.status == 304 and cached:
                _write_releases_cache(
                    cache_path,
                    {
                        "ok_at": moment,
                        "etag": resp.etag or stored_etag,
                        "releases": [_serialize_release(r) for r in cached],
                    },
                )
                log.debug(
                    "external %s: GitHub API returned 304; reusing cached release list (%d)",
                    tool.id,
                    len(cached),
                )
                return cached
            releases = usable_releases(resp.data if isinstance(resp.data, list) else [], tool)
            if not releases:
                raise ExternalToolError(f"no usable {tool.short} release was found")
            _write_releases_cache(
                cache_path,
                {
                    "ok_at": moment,
                    "etag": resp.etag,
                    "releases": [_serialize_release(r) for r in releases],
                },
            )
            log.debug("external %s: fetched %d releases from GitHub API", tool.id, len(releases))
            return releases

    assert api_error is not None
    from_redirect = _release_from_redirect(tool, redirect or updatecheck._github_latest_redirect)
    if from_redirect is not None:
        log.debug("external %s: using releases/latest redirect (%s)", tool.id, from_redirect.tag)
        return [from_redirect]
    if not tool.zip_asset and tool.sums_asset:
        log.debug("external %s: releases/latest redirect did not yield a release", tool.id)

    from_index = (index_releases or _releases_from_index)(tool)
    if from_index:
        log.debug(
            "external %s: using signed index document (%d releases)", tool.id, len(from_index)
        )
        return from_index
    log.debug("external %s: signed index document unavailable", tool.id)
    raise api_error


def fetch_release(
    tool: ExternalTool,
    *,
    fetch_json: Callable[..., Any] | None = None,
) -> Release:
    return fetch_releases(tool, fetch_json=fetch_json)[0]


def sha256_file(path: Path, *, cancel: Any = None) -> str:
    # An injected downloader may use its own cancellation object.
    return download.sha256_file(path, cancel=cancel if hasattr(cancel, "cancelled") else None)


def fetch_exe(
    tool: ExternalTool,
    release: Release,
    cache_dir: Path,
    *,
    get_text: Callable[[str], str] = _default_get_text,
    download_file: Callable[..., Any] = _default_download,
    emit: Callable[[Event], None] | None = None,
    cancel: Any = None,
) -> Path:
    """Download the release's exe into ``cache_dir/<tag>/`` and verify it; return its path.

    With ``emit``, a download (not a cached exe) reports a step and its progress (#2044).
    """
    if not _TAG_RE.fullmatch(release.tag):
        raise ExternalToolError("the release tag is not usable")
    if tool.zip_asset:
        return _fetch_zip_exe(
            tool, release, cache_dir, download_file=download_file, emit=emit, cancel=cancel
        )
    if not _github_only(release.exe_url):
        raise ExternalToolError(f"the {tool.short} download is not on GitHub, so it was not used")
    if release.sums_url:
        if not _github_only(release.sums_url):
            raise ExternalToolError(
                f"the {tool.short} download is not on GitHub, so it was not used"
            )
        try:
            expected = parse_sums(get_text(release.sums_url), tool.exe_asset)
        except (download.DownloadError, OSError) as exc:
            raise ExternalToolError(
                f"could not read the {tool.short} checksum file: {exc}"
            ) from exc
    else:
        expected = release.sha256.lower()
        if not _HASH_RE.fullmatch(expected):
            raise ExternalToolError(
                f"the {tool.short} download has no usable checksum, so it was not used"
            )
    dest = Path(cache_dir) / release.tag / tool.exe_asset
    try:
        if dest.is_file() and sha256_file(dest, cancel=cancel) == expected:
            _write_checked(dest, expected)
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        if emit is not None:
            emit(Event("step", f"Downloading {tool.short}…"))
        download_file(
            release.exe_url,
            dest,
            expected_sha256=expected,
            emit=_relabel_progress(tool, emit) if emit is not None else None,
            cancel=cancel,
        )
    except download.IntegrityError as exc:
        raise ExternalToolError(
            f"the {tool.short} download does not match its published checksum, so it was not used"
        ) from exc
    except (download.DownloadError, OSError) as exc:
        raise ExternalToolError(f"could not download {tool.short}: {exc}") from exc
    if sha256_file(dest, cancel=cancel) != expected:
        dest.unlink(missing_ok=True)
        raise ExternalToolError(
            f"the {tool.short} download does not match its published checksum, so it was not used"
        )
    _write_checked(dest, expected)
    return dest


_CHECKED_SUFFIX = ".sha256"


def _write_checked(exe: Path, digest: str) -> None:
    """Note next to ``exe`` the SHA-256 it matched in the release's checksum file."""
    try:
        atomicfile.write(exe.with_name(exe.name + _CHECKED_SUFFIX), digest + "\n")
    except OSError:  # the run goes on; this copy just will not serve offline
        pass


def _cached_tags(tool: ExternalTool, cache_dir: Path) -> list[Path]:
    try:
        entries = list(Path(cache_dir).iterdir())
    except OSError:
        return []
    return [
        p
        for p in entries
        if p.is_dir()
        and not p.is_symlink()
        and p.name not in tool.native_dlls
        and p.name.startswith(tool.tag_prefix)
        and _TAG_RE.fullmatch(p.name)
        and _version_key(p.name, tool.tag_prefix)  # a version, not e.g. "patcher-v-backup"
    ]


def cached_exe(
    tool: ExternalTool,
    cache_dir: Path,
    *,
    prefer: str = "",
    skip: tuple[str, ...] = (),
) -> tuple[str, Path] | None:
    """The newest cached exe that still matches the checksum it was verified against.

    Used when GitHub cannot be reached. ``prefer`` (the last release that started, #2131) is
    tried before a newer copy Nadare has never run; ``skip`` (releases that crashed at start)
    is passed over. An exe cached before this note existed counts only after an online run has
    checked it again.
    """
    folders = sorted(
        _cached_tags(tool, cache_dir),
        key=lambda p: _version_key(p.name, tool.tag_prefix),
        reverse=True,
    )
    ordered = [p for p in folders if p.name == prefer] + [p for p in folders if p.name != prefer]
    for folder in ordered:
        if folder.name in skip:
            continue
        exe = folder / tool.exe_asset
        note = exe.with_name(exe.name + _CHECKED_SUFFIX)
        try:
            if exe.is_symlink() or note.is_symlink() or not exe.is_file():
                continue
            noted = note.read_bytes().decode("ascii").strip()
            if _HASH_RE.fullmatch(noted) and sha256_file(exe) == noted:
                return folder.name, exe
        except (OSError, ValueError):  # unreadable or not text: try the next copy
            continue
    return None


#: Next to the version folders in a tool's cache: which releases crashed at start, and the
#: last one that did (#2131). Missing or corrupt means "nothing recorded", never a failed run.
VERSIONS_NAME = "versions.json"

#: How long a crash at start keeps a release skipped (#2327). A crash can come from the player's
#: setup (a prefix Wine refuses, a drive back with another owner) rather than the release; the
#: record then must not pin the player to an old release until upstream ships a newer one.
BAD_RECORD_SECONDS = 3 * 24 * 3600


@dataclass(frozen=True)
class ToolHistory:
    """What Nadare has learned about a tool's releases, kept per tool in its cache folder."""

    #: The last release that ran without crashing at start; never pruned (#2131).
    last_good: str = ""
    #: Release tag -> the newest release tag at the time it crashed at start. A newer release
    #: than that stops the skip, so a version can start working again after an upstream fix.
    bad: dict[str, str] = field(default_factory=dict)
    #: Release tag -> when it crashed at start (epoch seconds). A record older than
    #: :data:`BAD_RECORD_SECONDS` no longer skips the release (#2327).
    bad_at: dict[str, float] = field(default_factory=dict)

    def skipped(
        self, tool: ExternalTool, newest: str, *, now: float | None = None
    ) -> tuple[str, ...]:
        """The recorded-bad tags still worth skipping: none once a newer release exists,
        and none recorded more than :data:`BAD_RECORD_SECONDS` ago or ahead of the clock."""
        if not self.bad:
            return ()
        moment = time.time() if now is None else now
        recent = {
            tag: seen
            for tag, seen in self.bad.items()
            if feedcache.within(self.bad_at.get(tag, 0.0), moment, BAD_RECORD_SECONDS)
        }
        if not _is_version_tag(tool, newest):
            return tuple(recent)
        newest_key = _version_key(newest, tool.tag_prefix)
        return tuple(
            tag for tag, seen in recent.items() if _version_key(seen, tool.tag_prefix) >= newest_key
        )


def _is_version_tag(tool: ExternalTool, tag: object) -> bool:
    return (
        isinstance(tag, str)
        and tag.startswith(tool.tag_prefix)
        and _TAG_RE.fullmatch(tag) is not None
        and bool(_version_key(tag, tool.tag_prefix))
    )


def version_label(tool: ExternalTool, tag: str) -> str:
    """``0.6.23`` for ``patcher-v0.6.23``: how a crash message names the release (#2131)."""
    return tag.removeprefix(tool.tag_prefix) or tag


def load_history(tool: ExternalTool, cache_dir: Path) -> ToolHistory:
    """The tool's release record; a missing or unreadable file reads as an empty one."""
    try:
        data = json.loads((Path(cache_dir) / VERSIONS_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ToolHistory()
    if not isinstance(data, dict):
        return ToolHistory()
    raw = data.get("bad")
    raw_at = data.get("bad_at")
    dates = raw_at if isinstance(raw_at, dict) else {}
    bad: dict[str, str] = {}
    bad_at: dict[str, float] = {}
    if isinstance(raw, dict):
        for tag, seen in raw.items():
            when = dates.get(tag)
            # An undated record (from before #2327) is dropped: it may be a broken setup's.
            if (
                _is_version_tag(tool, tag)
                and _is_version_tag(tool, seen)
                and isinstance(when, (int, float))
                and not isinstance(when, bool)
            ):
                bad[tag] = seen
                bad_at[tag] = float(when)
    last_good = data.get("last_good")
    return ToolHistory(
        last_good=last_good if _is_version_tag(tool, last_good) else "",
        bad=bad,
        bad_at=bad_at,
    )


def save_history(tool: ExternalTool, cache_dir: Path, history: ToolHistory) -> None:
    """Write the release record; a folder Nadare cannot write must not fail the run.

    A bad release without a date is dated now.
    """
    now = time.time()
    bad_at = {tag: history.bad_at.get(tag, now) for tag in history.bad}
    try:
        atomicfile.write(
            Path(cache_dir) / VERSIONS_NAME,
            json.dumps(
                {"last_good": history.last_good, "bad": history.bad, "bad_at": bad_at},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            make_parent=True,
        )
    except OSError:
        pass


def mark_good(tool: ExternalTool, cache_dir: Path, tag: str) -> None:
    """Remember ``tag`` as the last release that started without crashing (#2131)."""
    if not _is_version_tag(tool, tag):
        return
    history = load_history(tool, cache_dir)
    bad = {bad_tag: seen for bad_tag, seen in history.bad.items() if bad_tag != tag}
    bad_at = {bad_tag: when for bad_tag, when in history.bad_at.items() if bad_tag in bad}
    save_history(tool, cache_dir, ToolHistory(last_good=tag, bad=bad, bad_at=bad_at))


def forget_crashes(tool: ExternalTool, cache_dir: Path) -> None:
    """Drop every crash record and keep the last good release (#2327).

    Called when a release known to start in this setup crashes at start: the setup is broken,
    so the crashes recorded before it may be the setup's too.
    """
    history = load_history(tool, cache_dir)
    if history.bad:
        save_history(tool, cache_dir, ToolHistory(last_good=history.last_good))


def mark_crashed_at_start(
    tool: ExternalTool, cache_dir: Path, tag: str, *, newest: str
) -> None:
    """Record ``tag`` as crashed at start, with the newest release seen at the time (#2131)."""
    if not _is_version_tag(tool, tag):
        return
    history = load_history(tool, cache_dir)
    bad = dict(history.bad)
    # An older release tried after a newer one crashed: that newer one is the newest seen, or
    # this record would not outlast it and the same release would be tried at every press.
    known = [t for t in (tag, newest, *history.bad.values()) if _is_version_tag(tool, t)]
    bad[tag] = max(known, key=lambda t: _version_key(t, tool.tag_prefix))
    bad_at = {**history.bad_at, tag: time.time()}
    last_good = "" if history.last_good == tag else history.last_good
    save_history(tool, cache_dir, ToolHistory(last_good=last_good, bad=bad, bad_at=bad_at))


def prune_cache(tool: ExternalTool, cache_dir: Path, *, keep: str | tuple[str, ...]) -> int:
    """Remove cached versions other than ``keep`` (and the last good one); return bytes freed.

    Only ``<tag_prefix>*`` folders are touched; anything else in ``cache_dir`` stays.
    """
    kept = {keep} if isinstance(keep, str) else set(keep)
    kept.add(load_history(tool, cache_dir).last_good)  # never prune the last one that ran (#2131)
    freed = 0
    for folder in _cached_tags(tool, cache_dir):
        if folder.name in kept:
            continue
        for item in folder.rglob("*"):
            if item.is_file() and not item.is_symlink():
                freed += item.stat().st_size
        shutil.rmtree(folder)
    return freed
#: The largest exe Nadare unpacks from a tool's zip (torikushiii's is 16 MB).
_MAX_EXE = 256 << 20


def _fetch_zip_exe(
    tool: ExternalTool,
    release: Release,
    cache_dir: Path,
    *,
    download_file: Callable[..., Any],
    emit: Callable[[Event], None] | None,
    cancel: Any,
) -> Path:
    """Download the release zip (checked against GitHub's sha256), then unpack only the exe."""
    expected = release.sha256.lower()
    if not _HASH_RE.fullmatch(expected):
        raise ExternalToolError(f"GitHub lists no checksum for the {tool.short} download")
    if not _github_only(release.exe_url):
        raise ExternalToolError(f"the {tool.short} download is not on GitHub, so it was not used")
    folder = Path(cache_dir) / release.tag
    archive = folder / tool.zip_asset.format(tag=release.tag)
    mismatch = (
        f"the {tool.short} download does not match its published checksum, so it was not used"
    )
    try:
        if not (archive.is_file() and sha256_file(archive, cancel=cancel) == expected):
            folder.mkdir(parents=True, exist_ok=True)
            if emit is not None:
                emit(Event("step", f"Downloading {tool.short}…"))
            download_file(
                release.exe_url,
                archive,
                expected_sha256=expected,
                emit=_relabel_progress(tool, emit) if emit is not None else None,
                cancel=cancel,
            )
            if sha256_file(archive, cancel=cancel) != expected:
                archive.unlink(missing_ok=True)
                raise ExternalToolError(mismatch)
        dest = folder / tool.exe_asset
        with zipfile.ZipFile(archive) as bundle:
            try:
                info = bundle.getinfo(tool.exe_asset)
            except KeyError:
                raise ExternalToolError(
                    f"the {tool.short} download does not hold {tool.exe_asset}"
                ) from None
            if info.is_dir() or info.file_size > _MAX_EXE:
                raise ExternalToolError(
                    f"{tool.exe_asset} in the {tool.short} download is unusable"
                )
            atomicfile.write(dest, bundle.read(info), mode=0o644)
        _write_checked(dest, sha256_file(dest, cancel=cancel))  # usable offline
    except download.IntegrityError as exc:
        raise ExternalToolError(mismatch) from exc
    except (download.DownloadError, OSError, zipfile.BadZipFile) as exc:
        raise ExternalToolError(f"could not download {tool.short}: {exc}") from exc
    return dest


# --------------------------------------------------------------------------- a headless tool's log


@dataclass(frozen=True)
class CliLog:
    """What a headless run wrote to its ``--log`` file."""

    #: ``stock``, ``patched``, ``mixed``, ``wrong_build``, ``unknown``, ``not_found``; empty
    #: when the run stopped before saying (``error`` then says why).
    status: str = ""
    message: str = ""
    error: str = ""
    patch: str = ""


_STATUS_RE = re.compile(r"^status: ([a-z_]+): (.*)$")
_PATCH_RE = re.compile(r"^patch (\S+) for ")


def parse_cli_log(text: str) -> CliLog:
    status = message = error = patch = ""
    for raw in text.splitlines():
        line = raw.strip()
        if match := _STATUS_RE.match(line):
            status, message = match.group(1), match.group(2).strip()
        elif line.startswith("error: "):
            error = line.removeprefix("error: ").strip()
        elif match := _PATCH_RE.match(line):
            patch = match.group(1)
    return CliLog(status=status, message=message, error=error, patch=patch)


# --------------------------------------------------------------------------- change record


def snapshot(root: Path, scan_paths: tuple[str, ...]) -> dict[str, tuple[int, int]]:
    """``{relative path: (size, mtime_ns)}`` for every file in ``scan_paths`` (stat only).

    An entry is a folder (walked) or a single file.
    """
    root = Path(root)
    out: dict[str, tuple[int, int]] = {}
    for rel in scan_paths:
        base = root / rel
        if base.is_file() and not base.is_symlink():
            st = base.stat()
            out[base.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
            continue
        for current, _dirs, names in os.walk(base):
            for name in names:
                path = Path(current) / name
                try:
                    if path.is_symlink():
                        continue
                    st = path.stat()
                except OSError:
                    continue
                out[path.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out


def changed_files(
    before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]
) -> list[str]:
    """Files that are new or whose size or mtime moved. Deleted files are not reported."""
    return sorted(rel for rel, meta in after.items() if before.get(rel) != meta)


def _safe_rel(root: Path, rel: str) -> Path:
    if not rel or Path(rel).is_absolute():
        raise ExternalToolError(f"not a path inside the game folder: {rel!r}")
    path = (root / rel).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise ExternalToolError(f"not a path inside the game folder: {rel!r}") from exc
    return path


def make_record(
    tool: ExternalTool,
    root: Path,
    *,
    tag: str,
    exe_sha256: str,
    changed: list[str],
    game_build: str | None,
    marker_sha256: str | None = None,
    created: Iterable[str] = (),
) -> ExternalRecord:
    root = Path(root)
    if not changed:
        raise ExternalToolError(f"{tool.short} did not change any game files")
    files: dict[str, str] = {}
    stamps = {}
    for rel in changed:
        path = _safe_rel(root, rel)
        try:
            before = path.stat()
            files[rel] = sha256_file(path)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns):
                stamps[rel] = (before.st_size, before.st_mtime_ns, files[rel])
        except OSError as exc:
            raise ExternalToolError(f"could not read {rel}: {exc.strerror or exc}") from exc
    return ExternalRecord(
        tool_id=tool.id, tag=tag, exe_sha256=exe_sha256, game_build=game_build, files=files,
        marker_sha256=marker_sha256, stamps=stamps,
        created=tuple(sorted(rel for rel in set(created) if rel in files)),
    )


def _state_path(root: Path) -> Path:
    state_dir = Path(root) / STATE_DIR
    try:
        mode = state_dir.lstat().st_mode
    except FileNotFoundError:
        return state_dir / STATE_NAME
    except OSError as exc:
        raise ExternalToolError(f"cannot inspect {STATE_DIR}: {exc}") from exc
    if stat.S_ISLNK(mode):
        raise ExternalToolError(
            f"{STATE_DIR} in the game folder is a symlink; remove it and retry"
        )
    if not stat.S_ISDIR(mode):
        raise ExternalToolError(f"{STATE_DIR} in the game folder is not a folder")
    return state_dir / STATE_NAME


#: The record lists every file a tool changed, so it can be large; never read only a part of it.
_STATE_LIMIT = 64 * 1024 * 1024


def _load_all(root: Path, *, to_change: bool = False) -> dict[str, Any]:
    """Every tool's record. ``to_change``: the caller saves it back, so what is on disk must not
    be lost: a damaged file is renamed aside, and a read error is raised."""
    try:
        path = _state_path(root)
        data = json.loads(
            atomicfile.read_regular_text(path, max_bytes=_STATE_LIMIT, whole=True)
        )
    except FileNotFoundError:
        return {}
    except (OSError, ExternalToolError):
        if to_change:
            raise
        return {}
    except ValueError:
        data = None
    if isinstance(data, dict):
        return data
    if to_change:
        kept = atomicfile.keep_aside(path)
        log.warning("the translation tool record in %s is damaged; kept as %s", root, kept.name)
    return {}


def save_record(root: Path, record: ExternalRecord) -> None:
    path = _state_path(root)
    data = _load_all(root, to_change=True)
    data[record.tool_id] = {
        "tag": record.tag,
        "exe_sha256": record.exe_sha256,
        "game_build": record.game_build,
        "files": record.files,
        "marker_sha256": record.marker_sha256,
    }
    if record.stamps:
        data[record.tool_id]["stamps"] = record.stamps
    if not record.complete:
        data[record.tool_id]["complete"] = False
    if record.earlier_markers:
        data[record.tool_id]["earlier_markers"] = list(record.earlier_markers)
    if record.created:
        data[record.tool_id]["created"] = list(record.created)
    atomicfile.write(path, json.dumps(data, indent=2, sort_keys=True), make_parent=True)


def load_record(root: Path, tool_id: str) -> ExternalRecord | None:
    item = _load_all(root).get(tool_id)
    if not isinstance(item, dict):
        return None
    files = item.get("files")
    tag, exe = item.get("tag"), item.get("exe_sha256")
    if not isinstance(files, dict) or not isinstance(tag, str) or not isinstance(exe, str):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        return None
    if not files:  # Nadare never saves one; a damaged file would read "applied" forever
        return None
    build = item.get("game_build")
    marker = item.get("marker_sha256")
    earlier = item.get("earlier_markers")
    if not isinstance(earlier, list):
        earlier = []
    created = item.get("created")
    if not isinstance(created, list):
        created = []
    stamps = item.get("stamps")
    return ExternalRecord(
        tool_id=tool_id,
        stamps={
            key: (value[0], value[1], value[2])
            for key, value in (stamps if isinstance(stamps, dict) else {}).items()
            if isinstance(value, list) and len(value) == 3
            and type(value[0]) is int and type(value[1]) is int
            and isinstance(value[2], str) and _HASH_RE.fullmatch(value[2])
        },
        tag=tag,
        exe_sha256=exe,
        game_build=build if isinstance(build, str) else None,
        files=dict(files),
        marker_sha256=marker if isinstance(marker, str) and _HASH_RE.fullmatch(marker) else None,
        complete=item.get("complete") is not False,
        earlier_markers=tuple(
            m for m in earlier if isinstance(m, str) and _HASH_RE.fullmatch(m)
        )[:_EARLIER_MAX],
        created=tuple(dict.fromkeys(c for c in created if isinstance(c, str) and c in files)),
    )


#: How many pre-update markers a record keeps.
_EARLIER_MAX = 4


def mark_incomplete(root: Path, tool_id: str) -> None:
    """A run stopped part way: what it changed is recorded, but the patch is not fully on."""
    record = load_record(root, tool_id)
    if record is not None and record.complete and state(root, record) == "applied":
        save_record(root, dataclasses.replace(record, complete=False))


def forget_missing(root: Path, record: ExternalRecord) -> ExternalRecord:
    """Drop the recorded files that no longer exist, and save the record if any were dropped.

    A game update can delete or rename files the tool once changed: a file that is gone is not
    the original text coming back, so it must not make the record read as partial (#2144).
    Nothing is dropped when every recorded file is gone (the record is then all there is).
    """

    def exists(rel: str) -> bool:
        try:
            return _safe_rel(Path(root), rel).is_file()
        except ExternalToolError:
            return False

    present = {rel: digest for rel, digest in record.files.items() if exists(rel)}
    if not present or len(present) == len(record.files):
        return record
    kept = dataclasses.replace(record, files=present)
    save_record(root, kept)
    return kept


def trust_marker(root: Path, tool: ExternalTool, record: ExternalRecord) -> ExternalRecord:
    """After the tool closed without changes: with its marker still patched, take the recorded
    files that now have other bytes as they are, and save the record if any changed.

    The tool looked at the game and found nothing to apply, so asking the player to apply
    again would loop (#2144). Those files stay on record with their bytes now: whatever wrote
    them, they are not the game's originals for sure, and an undo or a switch to another
    patcher must still put them back. A marker back to other bytes keeps the record as it is.
    """
    if not tool.marker or record.files.get(tool.marker) is None:
        return record
    if not _still_has(root, tool.marker, record.files[tool.marker]):
        return record
    files = dict(record.files)
    for rel, digest in record.files.items():
        if _still_has(root, rel, digest):
            continue
        try:
            files[rel] = sha256_file(_safe_rel(Path(root), rel))
        except (OSError, ExternalToolError):
            continue
    if files == record.files:
        return record
    trusted = dataclasses.replace(record, files=files)
    save_record(root, trusted)
    return trusted


def drop_undone(root: Path, *, keep: str = "") -> None:
    """Forget the records whose files are all back to the originals (except ``keep``'s).

    After another tool ran or Japanese was restored, an old "a game update undid it" record
    would otherwise come back on the page.
    """
    for tool in TOOLS:
        if tool.id != keep and state(root, load_record(root, tool.id)) == "undone":
            clear_record(root, tool.id)


def clear_record(root: Path, tool_id: str) -> None:
    path = _state_path(root)
    data = _load_all(root)
    if tool_id not in data:
        return
    del data[tool_id]
    if data:
        atomicfile.write(path, json.dumps(data, indent=2, sort_keys=True))
    else:
        path.unlink(missing_ok=True)


#: The states in which some of the tool's bytes are still in the game files.
IN_PLACE = ("applied", "partial")


def _still_has(root: Path, rel: str, digest: str) -> bool:
    try:
        return sha256_file(_safe_rel(Path(root), rel)) == digest
    except (OSError, ExternalToolError):
        return False


def _marker_sha(tool: ExternalTool | None, root: Path) -> str | None:
    if tool is None or not tool.marker:
        return None
    try:
        path = _safe_rel(Path(root), tool.marker)
        if path.is_symlink() or not path.is_file():
            return None
        return sha256_file(path)
    except (OSError, ExternalToolError):
        return None


def marker_matches_original(tool: ExternalTool, root: Path, record: ExternalRecord) -> bool:
    """Whether ``tool.marker`` on disk matches ``record.marker_sha256`` or ``earlier_markers``."""
    if not tool.marker:
        return False
    expected = {m for m in (record.marker_sha256, *record.earlier_markers) if m}
    if not expected:
        return False
    now = _marker_sha(tool, root)
    return now is not None and now in expected


def state(root: Path, record: ExternalRecord | None) -> str:
    """``none``; ``applied`` (every recorded file still has the tool's bytes); ``partial``
    (some do: an update or repair rewrote the others); or ``undone`` (none do, or the marker
    has its pre-patch bytes again: the tool's own undo ran)."""
    if record is None:
        return "none"
    tool = tool_by_id(record.tool_id)
    marker = tool.marker if tool and record.marker_sha256 else None
    stamps = {}
    paths = list(record.files)
    if marker and marker not in record.files:
        paths.append(marker)
    for rel in paths:
        try:
            path = _safe_rel(Path(root), rel)
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
            stamp = record.stamps.get(rel)
            if stamp and stamp[:2] == (info.st_size, info.st_mtime_ns):
                stamps[rel] = stamp
            else:
                digest = sha256_file(path)
                after = path.stat()
                if (info.st_size, info.st_mtime_ns) == (after.st_size, after.st_mtime_ns):
                    stamps[rel] = (info.st_size, info.st_mtime_ns, digest)
        except (OSError, ExternalToolError):
            continue
    if stamps != record.stamps:
        # A repair or a tool run may have replaced the record while we read large bundles.
        try:
            if load_record(root, record.tool_id) == record:
                save_record(root, dataclasses.replace(record, stamps=stamps))
        except (OSError, ExternalToolError):
            pass  # a read-only install can still report its state
    if marker and marker in stamps and stamps[marker][2] == record.marker_sha256:
        return "undone"
    kept = sum(rel in stamps and stamps[rel][2] == digest for rel, digest in record.files.items())
    if kept == len(record.files):
        return "applied" if record.complete else "partial"
    return "partial" if kept else "undone"


def in_place(root: Path) -> ExternalTool | None:
    """The tool whose edits are in the game files now, if any."""
    for tool in TOOLS:
        if state(root, load_record(root, tool.id)) in IN_PLACE:
            return tool
    return None


def blocking_message(root: Path) -> str | None:
    """Why an overlay must not be applied now: an external tool's edits are still in place."""
    for tool in TOOLS:
        record = load_record(root, tool.id)
        if state(root, record) in IN_PLACE:
            return (
                f"{tool.short} has changed this game's text files, so this patch was not "
                f"applied on top of it. {tool.undo_hint} first."
            )
    return None


# --------------------------------------------------------------------------- run


def run_tool(
    tool: ExternalTool,
    root: Path,
    exe: Path,
    *,
    tag: str,
    exe_sha256: str,
    run_in_prefix: Callable[[list[str]], int],
    consent: bool,
    game_build: str | None | Callable[[], str | None],
    args: tuple[str, ...] = (),
    started: Callable[[], float | None] | None = None,
) -> ExternalRecord | None:
    """Run the verified exe in the game's prefix and record the files it changed.

    Returns the record, or ``None`` when the run left the tool's patch off (its marker has its
    pre-patch bytes: the tool's own undo ran, or it only fetched official files); the record is
    then dropped. ``game_build`` may be a probe: it is then read after the run, because a tool
    can download an official game update before it patches. ``args`` follow the exe.

    ``started`` reports when the command really started (the prefix setup can copy the Steam
    Runtime first): a non-zero exit within :data:`CRASH_AT_START_SECONDS` of it, with no game
    file changed and the patch still on, raises :class:`ExternalToolCrashedAtStart` (#2131).

    A re-run that rewrites only some files (a repair put back a few) keeps the earlier files
    that still carry the tool's bytes in the record.
    """
    if not consent:
        raise ExternalToolError(f"{tool.short} runs only after you accept the notice")
    root = Path(root)
    began = time.monotonic()
    prior = load_record(root, tool.id)
    on_before = prior is not None and state(root, prior) in IN_PLACE
    # The tool's own bytes for the marker, while its patch is on.
    marker_patched = prior.files.get(tool.marker) if on_before and tool.marker else None
    # The pre-patch marker: kept from the run that first patched, while that patch is on and
    # its marker is still the tool's. A game update that replaced the marker made the update's
    # file the original to compare with (Neon review4, 12-01).
    original = (
        prior.marker_sha256
        if prior is not None
        and on_before
        and prior.marker_sha256
        and (marker_patched is None or _marker_sha(tool, root) == marker_patched)
        else _marker_sha(tool, root)
    )
    before = snapshot(root, tool.scan_paths)
    kept: dict[str, str] = {}
    prior_created: set[str] = set()
    if on_before:
        kept = {rel: d for rel, d in prior.files.items() if _still_has(root, rel, d)}
        prior_created = set(prior.created)
    # Every pre-patch marker this patch has known, newest first: the one from its first run and
    # the ones from before each game update since. A restore may put any of them back, also
    # after an update replaced all its files (the prior record reads "undone"; Neon review7).
    earlier: tuple[str, ...] = ()
    if prior is not None:
        known = (prior.marker_sha256, *prior.earlier_markers)
        earlier = tuple(dict.fromkeys(m for m in known if m and m != original))[:_EARLIER_MAX]
    left_on: list[int] = []

    def record_changes(clean: bool) -> tuple[list[str], bool]:
        """The changed files, and whether the patch is off after the run.

        ``clean``: the tool exited 0. A run that left the marker alone counts as an undo only
        then: one that died part way may have rewritten other files with its own text.
        """
        changed = changed_files(before, snapshot(root, tool.scan_paths))
        if not changed:
            return changed, False
        newly_created = {rel for rel in changed if rel not in before}
        now = _marker_sha(tool, root)
        # Back to a pre-patch marker: this one's, or one from before a game update (CPDD may
        # put its older backup back over the updated file; Neon review5/6, 12-01).
        marker_back = now is not None and (now == original or now in earlier)
        if marker_back and (clean or tool.marker in changed):
            # Off only when none of its files keep its bytes; else keep those on record, so
            # overlays and the other patcher stay refused (an undo that lost a backup).
            left = {rel: d for rel, d in kept.items() if _still_has(root, rel, d)}
            if left and prior is not None:
                markers = dict.fromkeys(m for m in (original, *earlier) if m)
                save_record(
                    root,
                    dataclasses.replace(
                        prior,
                        files=left,
                        marker_sha256=None,
                        complete=False,
                        earlier_markers=tuple(markers)[:_EARLIER_MAX],
                        created=tuple(sorted(rel for rel in prior_created if rel in left)),
                    ),
                )
                left_on.append(len(left))
                return changed, False
            clear_record(root, tool.id)
            return changed, True
        record = make_record(
            tool, root, tag=tag, exe_sha256=exe_sha256, changed=changed,
            game_build=game_build() if callable(game_build) else game_build,
            marker_sha256=original,
            created=newly_created,
        )
        record = dataclasses.replace(record, earlier_markers=earlier)
        if marker_back:  # died before the marker: the marker cannot tell whether it is on
            record = dataclasses.replace(record, marker_sha256=None, complete=False)
        elif not clean:  # stopped part way: what it changed is its, the rest may not be
            record = dataclasses.replace(record, complete=False)
        # Its untouched files from before stay on record, each on its own (Neon review6).
        still = {
            rel: d
            for rel, d in kept.items()
            if rel not in record.files and _still_has(root, rel, d)
        }
        merged_files = {**still, **record.files} if still else record.files
        all_created = tuple(
            sorted(rel for rel in merged_files if rel in newly_created or rel in prior_created)
        )
        if still or all_created != record.created:
            record = dataclasses.replace(record, files=merged_files, created=all_created)
        save_record(root, record)
        return changed, False

    try:
        code = run_in_prefix([str(exe), *args])
    except OSError as exc:
        record_changes(clean=False)
        raise ExternalToolError(f"could not start {tool.short}: {exc.strerror or exc}") from exc
    except BaseException:
        # Stopped or crashed mid-run: whatever it rewrote must still guard the overlays.
        record_changes(clean=False)
        raise
    changed, off = record_changes(clean=not code)
    if code:
        if off:
            raise ExternalToolError(
                f"{tool.short} exited with code {code}; its patch is off and the original "
                "Japanese files are back."
            )
        if changed:
            raise ExternalToolError(
                f"{tool.short} exited with code {code} after changing {len(changed)} game "
                f"files. {tool.undo_hint} to undo them."
            )
        start = began
        if started is not None:
            reported = started()
            if reported is not None:
                start = reported
        if time.monotonic() - start <= CRASH_AT_START_SECONDS:
            raise ExternalToolCrashedAtStart(
                f"{tool.short} exited with code {code} without changing game files",
                tag=tag,
                code=code,
            )
        raise ExternalToolError(f"{tool.short} exited with code {code} without changing game files")
    if not changed:
        kept = prior if prior is not None and state(root, prior) in IN_PLACE else None
        raise ExternalToolUnchanged(f"{tool.short} did not change any game files", kept)
    if left_on:
        files = (
            "1 game file still has" if left_on[0] == 1 else f"{left_on[0]} game files still have"
        )
        raise ExternalToolError(
            f"{tool.short} put back only part of the Japanese text: {files} its changes. "
            f"{tool.undo_hint} again to put the rest back."
        )
    if off:
        return None
    record = load_record(root, tool.id)
    assert record is not None
    return record


# --------------------------------------------------------------------------- launcher config

LAUNCHER_CONFIG = "game-launcher-config.json"
_WRITTEN_BY = "Nadare"


def write_launcher_config(tool: ExternalTool, root: Path) -> None:
    """Write the official launcher's config file the tool reads, when Nadare may.

    Nadare installs without the official launcher, so the file is missing. One the official
    launcher wrote is left alone; one Nadare wrote is refreshed with the installed version.
    """
    if tool.launcher_config is None:
        return
    root = Path(root)
    path = root / LAUNCHER_CONFIG
    if path.is_symlink():
        raise ExternalToolError(f"{LAUNCHER_CONFIG} in the game folder is a link; not touched")
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            current = None
        if not (isinstance(current, dict) and current.get("written_by") == _WRITTEN_BY):
            return
    version = gameversion.read_install_version(root)
    if not version:
        raise ExternalToolError(
            f"Nadare does not know the installed game version, which {tool.short} needs. "
            "Run Update or Repair files first."
        )
    data = {**tool.launcher_config, "version": version, "written_by": _WRITTEN_BY}
    atomicfile.write(path, json.dumps(data, ensure_ascii=False) + "\n", mode=0o644)
