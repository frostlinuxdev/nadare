# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace: the published game file list and the game's own version file (#1979).

The game's own file list is not public, so an index node publishes it in plain form as
``silverpalace/silverpalace.json``, with its SHA-256 in ``silverpalace/index.json`` (the
Stella Sora model, #1452). The client trusts the list only through that hash, downloads
each file from the publisher's own CDN hosts, and checks it by size and MD5. A newer list
that drops a file removes it from the install.

The list can carry launch arguments the publisher's server sends to its launcher; Nadare
passes them to the game unchanged.

The publisher's launcher keeps the installed version in ``SDKGamedata/Version/game.conf.dat``:
one JSON line and, on the next line, that line's SHA-256 (a check, not a secret). Nadare
reads it to show the version of an install the launcher made, and writes it after every sync
so the launcher would recognise a Nadare install.

The game only runs when its launcher starts it, so Play opens that launcher. The publisher
replaces its installer from time to time, so Nadare does not name one: the official site's
download link redirects to the current one, and Nadare reads where it points without
following it. The installer has no published hash: an index node pins each one (trust on
first use) under ``catalog/archive-pins/silverpalace-installer.json``, and a client refuses
an installer the pin does not name, before downloading it (#1593).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from .. import directdl, download, gamedrive, hosting
from ..gameversion import version_older

#: The index pin tag for the launcher installer.
INSTALLER_PIN_TAG = "silverpalace-installer"
#: The official site's download link for the global PC launcher; it redirects to the current
#: installer on the publisher's CDN (12-11: 1.2.8.2345).
DOWNLOAD_LINK = (
    "https://hestore.elementagames.com/api/he/download"
    "?appId=sdk_launchen_prod&source=KHNpZ21vYnx8KQ&platform=global_prod"
)
#: The publisher's domain; the installer is accepted only there (or under it).
INSTALLER_HOSTS = ("elementagames.com",)


class InstallerLinkError(RuntimeError):
    """The site's download link did not lead to a publisher installer."""


def installer_host_allowed(url: str) -> bool:
    """True when ``url`` is https on the publisher's domain (or one under it)."""
    text = str(url)
    if any(c.isspace() or c == "\\" for c in text):
        return False
    try:
        parsed = urllib.parse.urlsplit(text)
        parsed.port  # noqa: B018 - raises for a port that is not a number
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == allowed or host.endswith("." + allowed) for allowed in INSTALLER_HOSTS
    )


def resolve_installer_url(redirect: Callable[[str], str | None] | None = None) -> str:
    """The installer the site's download link points to now (a request, no download)."""
    if redirect is None:
        from .. import updatecheck

        redirect = updatecheck.redirect_location
    try:
        location = redirect(DOWNLOAD_LINK)
    except Exception as exc:  # noqa: BLE001 - any network problem means no installer
        raise InstallerLinkError(f"the site's download link did not answer: {exc}") from exc
    if not isinstance(location, str):
        raise InstallerLinkError("the site's download link did not point to an installer")
    try:
        parsed = urllib.parse.urlparse(location)
    except ValueError as exc:
        raise InstallerLinkError(f"the download link points to a bad address: {exc}") from exc
    if parsed.fragment or (parsed.query and parsed.query.strip()):
        # A signed or tracked address would change on every request; no pin could name it.
        raise InstallerLinkError(f"the site's download link points to an unexpected {location}")
    url = urllib.parse.urlunparse(parsed._replace(query="", fragment=""))
    if not installer_host_allowed(url) or not parsed.path.lower().endswith(".exe"):
        raise InstallerLinkError(
            f"the site's download link points to {url}, not the publisher's installer"
        )
    return url


#: The game's tag in the published index and in a plan.
GAME_TAG = "silverpalace"
#: The game's start file, at the top of the game folder.
GAME_EXE = "SilverPalaceClient.exe"
#: The newest list format this Nadare reads.
SCHEMA = 1
#: Game files come only from the publisher's own domains (and their subdomains).
ALLOWED_DOMAINS = ("elementagames.com", "silverpalacegame.com")
_MD5 = re.compile(r"[0-9a-fA-F]{32}")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
#: Server launch arguments: at most this many, each at most this long.
MAX_LAUNCH_ARGS = 64
MAX_LAUNCH_ARG = 1024

#: The launcher's version file, relative to the game folder.
GAME_CONF = ("SDKGamedata", "Version", "game.conf.dat")
#: The real file is a few hundred bytes; anything this large is not it.
_GAME_CONF_MAX = 64 * 1024
#: Where the game keeps the packs of its file list; its own patches replace files here (#2405).
GAME_PACKS_DIR = "SilverPalace/Saved/PersistentDownloadDir/Paks/"
#: The game's own version file: the list ships it, and the game rewrites it as it patches.
GAME_VERSION_FILE = "SilverPalace/Saved/Version/Version.txt"
_GAME_VERSION_MAX = 64
#: Dotted numbers only ("1.0.0.0"), at most 4 parts of up to 6 digits.
_VERSION_RE = re.compile(r"\A\d{1,6}(?:\.\d{1,6}){1,3}\Z")


class ManifestError(directdl.DirectError):
    """The published file list is missing, does not match its hash, or is malformed."""


@dataclass(frozen=True)
class ManifestFile:
    path: str
    size: int
    md5: str
    url: str  # relative to each base URL


@dataclass(frozen=True)
class Manifest:
    version: str
    base_urls: tuple[str, ...]
    files: tuple[ManifestFile, ...]
    generated_at: str = ""
    source: str = ""
    launch_args: tuple[str, ...] = ()


def host_allowed(url: str) -> bool:
    """An https URL on one of the publisher's domains, with no user info."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and not parsed.username
        and not parsed.password
        and any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)
    )


def _base_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ManifestError(f"base_urls has an empty or non-string entry: {value!r}")
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname:
        raise ManifestError(f"base URL is not a plain https URL: {value!r}")
    if not host_allowed(value):
        raise ManifestError(f"base URL host is not the publisher's: {value!r}")
    return value if value.endswith("/") else value + "/"


def _file_url(value: Any) -> str:
    """A path relative to the base URLs: no scheme, no host, no ``..``."""
    if not isinstance(value, str) or not value.strip("/"):
        raise ManifestError(f"file url is empty: {value!r}")
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme or parsed.netloc or value.startswith("//"):
        raise ManifestError(f"file url must be relative to the base URLs: {value!r}")
    try:
        return directdl.safe_relative_path(value.lstrip("/"))
    except directdl.DirectError as exc:
        raise ManifestError(f"file url is unsafe: {exc}") from None


def _launch_args(value: Any) -> tuple[str, ...]:
    """The server's launch arguments: a list of non-empty strings, or nothing."""
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_LAUNCH_ARGS:
        raise ManifestError(f"launch_args must be a list of at most {MAX_LAUNCH_ARGS} strings")
    for arg in value:
        if not isinstance(arg, str) or not arg or "\0" in arg or len(arg) > MAX_LAUNCH_ARG:
            raise ManifestError(f"launch_args has a bad entry: {str(arg)[:80]!r}")
    return tuple(value)


def _parse(payload: Any, source: str = "") -> Manifest:
    if not isinstance(payload, dict):
        raise ManifestError("the file list is not an object")
    schema = payload.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or not 1 <= schema <= SCHEMA:
        raise ManifestError(f"unsupported schema {schema!r} (this Nadare reads up to {SCHEMA})")
    if payload.get("game_tag") != GAME_TAG:
        raise ManifestError(f"game_tag is {payload.get('game_tag')!r}, not {GAME_TAG!r}")
    version = payload.get("version")
    if not isinstance(version, str) or not version:
        raise ManifestError("the file list has no version")
    bases = payload.get("base_urls")
    if not isinstance(bases, list) or not bases:
        raise ManifestError("the file list has no base_urls")
    base_urls = tuple(_base_url(b) for b in bases)
    raw_files = payload.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise ManifestError("the file list has no files")
    files: list[ManifestFile] = []
    seen: set[str] = set()
    for item in raw_files:
        if not isinstance(item, dict):
            raise ManifestError(f"a file entry is not an object: {item!r}")
        try:
            path = directdl.safe_relative_path(item.get("path"))
        except directdl.DirectError as exc:
            raise ManifestError(f"file path is unsafe: {exc}") from None
        # Windows (and so Wine) resolves names case-insensitively: one file, one entry.
        if path.lower() in seen:
            raise ManifestError(f"the file list names a path twice: {path!r}")
        seen.add(path.lower())
        size = item.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ManifestError(f"bad size for {path!r}: {size!r}")
        md5 = item.get("md5")
        if not isinstance(md5, str) or not _MD5.fullmatch(md5):
            raise ManifestError(f"bad md5 for {path!r}: {md5!r}")
        files.append(ManifestFile(path, size, md5.lower(), _file_url(item.get("url"))))
    return Manifest(
        version=version,
        base_urls=base_urls,
        files=tuple(files),
        generated_at=str(payload.get("generated_at", "")),
        source=source,
        launch_args=_launch_args(payload.get("launch_args")),
    )


def require_game(manifest: Manifest) -> Manifest:
    """``manifest`` when it lists the game's program; else refuse it.

    The list is the whole game, so a cut-off one would remove what it does not name.
    """
    if not any(entry.path.lower() == GAME_EXE.lower() for entry in manifest.files):
        raise ManifestError(f"the file list does not include {GAME_EXE}")
    return manifest


def _is_url(source: str) -> bool:
    return urllib.parse.urlparse(source).scheme in ("http", "https")


def _read(source: str, timeout: int) -> bytes:
    if _is_url(source):
        host = urllib.parse.urlparse(source).hostname

        def same_host(target: str) -> bool:
            return urllib.parse.urlparse(target).hostname == host

        try:
            return download.http_get(source, timeout=timeout, redirect_allowed=same_host)
        except Exception as exc:  # noqa: BLE001 - every fetch problem is a list problem
            raise ManifestError(f"cannot fetch {source}: {exc}") from exc
    try:
        return Path(source).expanduser().read_bytes()
    except OSError as exc:
        raise ManifestError(f"cannot read {source}: {exc}") from exc


def _json(raw: bytes, source: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"{source} is not valid JSON: {exc}") from exc


def load_manifest(source: str, *, timeout: int = 60) -> Manifest:
    """Load the list through the index at ``source`` (a URL or a local path).

    The index's SHA-256 is what ties the list to Nadare's published index; an entry
    without a valid one is refused, not trusted (as for Stella Sora, #789 F5).
    """
    if not source or not str(source).strip():
        raise ManifestError("no file list configured")
    source = str(source).strip()
    index = _json(_read(source, timeout), source)
    entry = index.get(GAME_TAG) if isinstance(index, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
        raise ManifestError(f"the index has no entry for {GAME_TAG!r}")
    expected = entry.get("sha256")
    if not isinstance(expected, str) or not _SHA256.fullmatch(expected):
        raise ManifestError(f"the index entry for {GAME_TAG!r} has no valid sha256")
    if _is_url(source):
        target = urllib.parse.urljoin(source, entry["url"])
    else:
        target = str(Path(source).expanduser().resolve().parent / entry["url"])
    raw = _read(target, timeout)
    if hashlib.sha256(raw).hexdigest() != expected.lower():
        raise ManifestError(f"{target} does not match the sha256 in the index")
    return _parse(_json(raw, target), target)


def configured_manifest(
    profile: dict[str, Any] | None = None, env: dict[str, str] | None = None
) -> str:
    """The list's index: ``SILVERPALACE_MANIFEST_INDEX``, the profile, else Nadare's index."""
    environment = os.environ if env is None else env
    raw = str(environment.get("SILVERPALACE_MANIFEST_INDEX", "") or "").strip()
    if raw:
        return raw
    profile = profile or {}
    value = profile.get("manifest_index")
    if value in (None, "") and isinstance(profile.get("extra"), dict):
        value = profile["extra"].get("manifest_index")
    if value not in (None, ""):
        return str(value).strip()
    return hosting.silverpalace_index_url()


def to_plan(manifest: Manifest) -> directdl.Plan:
    """The list as a plan: each file from the first host, the others as mirrors."""
    primary, *others = manifest.base_urls

    def url(base: str, entry: ManifestFile) -> str:
        # The publisher's list is already URL-encoded (``+`` as ``%2B``); decode first so a
        # second quote cannot turn ``%2B`` into ``%252B`` (#1979).
        return base + urllib.parse.quote(urllib.parse.unquote(entry.url), safe="/")

    allowed: Callable[[str], bool] = host_allowed
    return directdl.Plan(
        game_tag=GAME_TAG,
        version=manifest.version,
        files=tuple(
            directdl.RemoteFile(
                path=entry.path,
                url=url(primary, entry),
                size=entry.size,
                md5=entry.md5,
                mirrors=tuple(url(base, entry) for base in others),
            )
            for entry in manifest.files
        ),
        exe=GAME_EXE,
        extra={"launch_args": manifest.launch_args},
        redirect_allowed=allowed,
        # The list is the whole game: a file a newer one drops is removed.
        prune_files=True,
    )


def resolve(fetch: Any = None, *, manifest_index: str) -> directdl.Plan:
    """The plan from the list at ``manifest_index`` (``fetch`` is unused: the list is static)."""
    return to_plan(require_game(load_manifest(manifest_index)))


def game_conf_text(version: str, install_path: str, install_date: str) -> str:
    """The launcher's ``game.conf.dat``: the fields in its order, then the line's SHA-256."""
    fields = [
        {"pakRV": ""},
        {"gamePackageEnv": "Release"},
        {"GameInstallTime": install_date},
        {"gamePackageVersion": version},
        {"GameStartTime": ""},
        {"gamePackageRegion": "glb_release"},
        {"gamePackagePlatform": "official"},
        {"mainPackageRV": ""},
        {"SilverPalacerPath": install_path},
    ]
    line = json.dumps(fields, separators=(",", ":"), ensure_ascii=False)
    return line + "\n" + hashlib.sha256(line.encode("utf-8")).hexdigest()


def _read_game_file(
    install_dir: Path | str | None, parts: Sequence[str], limit: int
) -> bytes | None:
    """A small regular file under the game folder, or ``None``.

    A link on the way or at the end, a folder, a FIFO or a file over ``limit`` gives ``None``.
    """
    if not install_dir:
        return None
    folder = Path(install_dir)
    path = folder.joinpath(*parts)
    # A link on the way (SDKGamedata -> elsewhere) would read a file outside the game folder.
    step = path.parent
    while step != folder:
        if step.is_symlink():
            return None
        step = step.parent
    try:
        # Not blocking: a FIFO here would otherwise hang Play.
        fd = os.open(
            path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        return os.read(fd, limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_game_conf(install_dir: Path | str | None) -> dict[str, str] | None:
    """The fields of the launcher's version file, or ``None`` if absent or not intact.

    A link, a folder, an oversized or undecodable file, or a line whose SHA-256 does not
    match gives ``None``.
    """
    raw = _read_game_file(install_dir, GAME_CONF, _GAME_CONF_MAX)
    if raw is None:
        return None
    try:
        line, digest = raw.decode("utf-8").split("\n")[:2]
        items = json.loads(line)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    # A Windows writer may or may not have hashed the line's carriage return.
    digest = digest.strip().lower()
    if not any(
        hashlib.sha256(form.encode("utf-8")).hexdigest() == digest
        for form in {line, line.rstrip("\r")}
    ):
        return None
    if not isinstance(items, list):
        return None
    fields: dict[str, str] = {}
    for item in items:
        if isinstance(item, dict):
            fields.update({str(k): str(v) for k, v in item.items() if isinstance(v, str)})
    return fields


def read_game_version(install_dir: Path | str | None) -> str | None:
    """``gamePackageVersion`` from the launcher's version file, or ``None``."""
    fields = read_game_conf(install_dir)
    version = (fields or {}).get("gamePackageVersion", "").strip()
    return version if _VERSION_RE.match(version) else None


def version_floor(version: object) -> str | None:
    """Compare the leading number even when a list or launcher adds a hotfix suffix."""
    if not isinstance(version, str):
        return None
    found = re.match(r"\d{1,6}(?:\.\d{1,6}){1,3}(?![\d.])", version.strip())
    return found.group(0) if found else None


def read_game_version_floor(install_dir: Path | str | None) -> str | None:
    """The version file's leading dotted number, also for ``1.2.9.0-hotfix`` forms."""
    fields = read_game_conf(install_dir)
    return version_floor((fields or {}).get("gamePackageVersion"))


def read_patched_version(install_dir: Path | str | None) -> str | None:
    """The version in the game's own ``Version.txt`` (``1.0.0.17``), or ``None``."""
    raw = _read_game_file(install_dir, GAME_VERSION_FILE.split("/"), _GAME_VERSION_MAX)
    try:
        version = raw.decode("ascii").strip() if raw is not None else ""
    except UnicodeDecodeError:
        return None
    return version if _VERSION_RE.match(version) else None


def leave_to_game(
    plan: directdl.Plan, install_dir: Path | str, *, recorded: str | None
) -> directdl.Plan:
    """``plan`` without the files the game took over by patching itself (#2405).

    The game moves its ``Version.txt`` past the version Nadare installed (``recorded``; the
    list's version without a record) and deletes list files under :data:`GAME_PACKS_DIR` its
    own packs replace. From then on a missing file there is the game's business, and its
    ``Version.txt`` is its own while not older than the list's. Present files are still
    checked; files outside the pack folder are untouched. Left-out paths are never pruned.
    """
    found = read_patched_version(install_dir)
    # Only the leading number has an order: a list may call its version ``1.0.0.0-hotfix``.
    listed = version_floor(plan.version) or plan.version
    if found is None or not version_older(version_floor(recorded) or listed, found):
        return plan
    root = Path(install_dir)
    keep_version = not version_older(found, listed)
    files: list[directdl.RemoteFile] = []
    kept: set[str] = set()
    for rf in plan.files:
        if rf.path == GAME_VERSION_FILE and keep_version:
            kept.add(rf.path)
        elif rf.path.startswith(GAME_PACKS_DIR) and not os.path.lexists(root / rf.path):
            kept.add(rf.path)
        else:
            files.append(rf)
    if not kept:
        return plan
    return replace(plan, files=tuple(files), keep_paths=plan.keep_paths | kept)


def windows_path(prefix: Path, folder: Path, *, drives: bool = True) -> str:
    """``folder`` as the game sees it.

    Under ``C:`` inside the prefix; else through the deepest drive of the prefix that holds it
    (the game's own drive, #2405), as Wine names it; else under ``Z:``. ``drives=False`` gives
    the ``Z:`` form older Nadare wrote.
    """
    try:
        parts: Sequence[str] = folder.relative_to(prefix / "drive_c").parts
        drive = "C:"
    except ValueError:
        held = _drive_holding(prefix, folder) if drives else None
        if held is not None:
            drive, parts = held
        else:
            parts = PurePosixPath(folder).parts[1:]
            drive = "Z:"
    return drive + "\\" + "\\".join(parts)


def _drive_holding(prefix: Path, folder: Path) -> tuple[str, Sequence[str]] | None:
    """The deepest ``dosdevices`` drive (not ``C:`` or ``Z:``) whose folder holds ``folder``."""
    devices = Path(prefix) / "dosdevices"
    real = Path(os.path.realpath(folder))
    best: tuple[int, str, Sequence[str]] | None = None
    try:
        links = list(devices.iterdir())
    except OSError:
        return None
    for link in links:
        name = link.name.lower()
        if len(name) != 2 or name[1] != ":" or not name[0].isalpha() or name[0] in "cz":
            continue
        if gamedrive.wine_owns(devices, name[0]):  # Wine rewrites this letter at start (#2406)
            continue
        try:
            if not link.is_symlink() or not link.is_dir():
                continue
            root = Path(os.path.realpath(link))
            parts = real.relative_to(root).parts
        except (OSError, ValueError):
            continue
        if best is None or len(root.parts) > best[0]:
            best = (len(root.parts), name[0].upper() + ":", parts)
    return None if best is None else (best[1], best[2])
