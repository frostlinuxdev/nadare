# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Update the running AppImage in place (#771).

The update banner used to send people to the release page. When Nadare runs from a writable
AppImage it can instead download the new file itself: check its SHA-256 against the hash the
Nadare index publishes (and the release's ``SHA256SUMS``, which must agree), put it next to the
old one, keep the old one until the new one has started, and restart on request.

Nothing here talks to the GUI. The user is always asked first; this module only knows how.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import atomicfile, channel, download, indexfetch, paths, sandbox, updatelinks
from .updatecheck import UpdateInfo

log = logging.getLogger(__name__)

_RELEASE_PAGE = re.compile(
    r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/releases/tag/(v[0-9][A-Za-z0-9._+-]*)$"
)
_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_SUMS_LINE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+?)\s*$")
#: Environment the AppImage runtime sets; a child started from the new file must not inherit it.
_APPIMAGE_ENV = ("APPIMAGE", "APPDIR", "ARGV0", "OWD")
INDEX_DOC = "app/releases.json"
BACKUP_SUFFIX = ".previous"
#: The update's note of the exact backup it made, for :func:`cleanup_previous` (#1478).
RECEIPT = "selfupdate-previous.json"
_SUMS_MAX_BYTES = 64 * 1024


class SelfUpdateError(Exception):
    """The update was refused or failed; the message is meant for the user."""


@dataclass(frozen=True)
class AssetUrls:
    appimage: str
    sums: str
    filename: str

    @property
    def signature(self) -> str:
        """The detached release signature published next to the AppImage (``release/sign.sh``)."""
        return self.appimage + ".asc"


@dataclass(frozen=True)
class Expected:
    sha256: str
    #: Where the hash came from; always ``"index"`` (the release's own SHA256SUMS never decides).
    source: str


def asset_urls(info: UpdateInfo) -> AssetUrls | None:
    """Where the new AppImage and its checksums live, or ``None`` when we cannot say.

    Only GitHub release pages are understood; any other host keeps the old banner behaviour.
    """
    match = _RELEASE_PAGE.match(info.url or "")
    if match is None:
        return None
    owner, repo, tag = match.groups()
    if tag[1:] != info.version or ".." in owner + repo:
        return None
    base = f"https://github.com/{owner}/{repo}/releases/download/{tag}/"
    filename = f"Nadare-{info.version}-x86_64.AppImage"
    return AssetUrls(base + filename, base + "SHA256SUMS", filename)


def download_host_allowed(url: str) -> bool:
    """True for an https URL on a GitHub release host (also checked on every redirect)."""
    return download.github_release_allowed(url)


#: Why Nadare can only offer Download (#1247); "" means it can replace itself.
MANAGED = "managed"
NOT_APPIMAGE = "not-appimage"
NOT_WRITABLE = "not-writable"
SHARED_FOLDER = "shared-folder"
NO_ASSET = "no-asset"


def _code_path() -> Path:
    """Location of this module on disk (injectable for tests)."""
    return Path(os.path.realpath(__file__))


def _running_inside_appdir(env: Mapping[str, str]) -> bool:
    """True when ``$APPDIR`` is an absolute path containing the running Nadare code (#2478)."""
    raw = env.get("APPDIR")
    if not raw:
        return False
    appdir = Path(raw)
    if not appdir.is_absolute():
        return False
    try:
        resolved = Path(os.path.realpath(appdir))
        return _code_path().is_relative_to(resolved)
    except OSError:
        return False


def _resolve_appimage_path(raw: str) -> Path | None:
    """Resolve an absolute ``$APPIMAGE`` path to its real file, or ``None`` (#2478)."""
    candidate = Path(raw)
    if not candidate.is_absolute():
        return None
    try:
        return candidate.resolve(strict=True)
    except OSError:
        return None


def _is_type2_appimage(path: Path) -> bool:
    """True when ``path`` is a regular ELF file with AppImage type-2 magic ``AI\\x02`` (#2478)."""
    try:
        if not path.is_file():
            return False
        with path.open("rb") as handle:
            header = handle.read(11)
    except OSError:
        return False
    return len(header) >= 11 and header[:4] == b"\x7fELF" and header[8:11] == b"AI\x02"


def why_not_replaceable(env: Mapping[str, str] | None = None) -> str:
    """Why the running AppImage cannot be replaced by Nadare ("" when it can)."""
    env = os.environ if env is None else env
    if (
        env.get("NADARE_MANAGED_UPDATES") in ("1", "pkgbuild")
        or sandbox.in_flatpak()
        or channel.is_unstable()
    ):
        return MANAGED
    if platform.machine() != "x86_64":
        return NOT_APPIMAGE
    raw = env.get("APPIMAGE")
    if not raw or not _running_inside_appdir(env):
        return NOT_APPIMAGE
    path = _resolve_appimage_path(raw)
    if path is None or not _is_type2_appimage(path):
        return NOT_APPIMAGE
    if not os.access(path.parent, os.W_OK | os.X_OK):
        return NOT_WRITABLE
    if not _only_this_user_controls(path):
        return SHARED_FOLDER
    return ""


def appimage_target(env: Mapping[str, str] | None = None) -> Path | None:
    """The AppImage file this process runs from, if Nadare may replace it; else ``None``."""
    env = os.environ if env is None else env
    if why_not_replaceable(env):
        return None
    return _resolve_appimage_path(env["APPIMAGE"])


_MOVE_OR_TOOL = (
    "Move the AppImage to a folder you own (for example ~/Applications) and Nadare can update "
    "itself there, or let Gear Lever or AppImageUpdate keep it up to date "
    "(the AppImage carries their update information)."
)


def download_only_reason(code: str, path: Path | None) -> tuple[str, str]:
    """``(short, detail)`` telling the user why Update is Download, and what to do (#1247)."""
    if not code:
        return "", ""
    folder = str(path.parent) if path is not None else "its folder"
    if code == NOT_WRITABLE:
        return (
            "Nadare cannot replace itself in this folder.",
            f"You cannot write to {folder}, so Nadare cannot put the new version there. "
            + _MOVE_OR_TOOL,
        )
    if code == SHARED_FOLDER:
        return (
            "Nadare will not replace itself in a folder others can change.",
            f"{folder} (or the AppImage) can be changed by another user, so a self-update there "
            "would not be safe. " + _MOVE_OR_TOOL,
        )
    if code == MANAGED:
        return (
            "Your package manager updates this copy of Nadare.",
            "Update Nadare the way you installed it (Flatpak, AUR or your distribution's "
            "package manager).",
        )
    if code == NO_ASSET:
        return (
            "This release has no AppImage Nadare can install by itself.",
            "Download the new version from the release page.",
        )
    return (
        "This copy of Nadare is not running as an AppImage, so it cannot update itself.",
        "Download the new version from the release page.",
    )


def _only_this_user_controls(path: Path) -> bool:
    """The AppImage is ours, and no other user can swap files in its folder (#811).

    A world-writable folder needs the sticky bit; a group-writable one is fine only for the
    user's own group (umask 002 makes 775 folders common on per-user-group systems).
    """
    try:
        info = path.stat()
        folder = path.parent.stat()
    except OSError:
        return False
    if info.st_uid != os.getuid():
        return False
    mode = folder.st_mode
    if mode & stat.S_IWOTH and not mode & stat.S_ISVTX:
        return False
    if mode & stat.S_IWGRP and folder.st_gid != os.getgid():
        return False
    return True


def _index_document() -> Any:
    # The whole result: whether it came from the saved copy changes what a mismatch means.
    return indexfetch.fetch_json(INDEX_DOC, validate=_looks_like_release_doc)


def _looks_like_release_doc(data: Any) -> bool:
    """True only for a document whose x86_64 hashes :func:`_index_hash` can use."""
    if not isinstance(data, dict) or not isinstance(data.get("releases"), dict):
        return False
    for release in data["releases"].values():
        if not isinstance(release, dict):
            return False
        entry = release.get("x86_64")
        if entry is None:
            continue
        if not isinstance(entry, dict):
            return False
        digest = entry.get("sha256")
        if digest is not None and (not isinstance(digest, str) or not _SHA256.fullmatch(digest)):
            return False
    return True


def _fetch_sums(url: str) -> str:
    with download.http_open(url, timeout=15, redirect_allowed=download_host_allowed) as resp:
        data = resp.read(_SUMS_MAX_BYTES + 1)
    if len(data) > _SUMS_MAX_BYTES:
        raise download.DownloadError(f"checksum file too large (over {_SUMS_MAX_BYTES} bytes)")
    return data.decode("utf-8", "replace")


def _index_hash(info: UpdateInfo, fetch_index: Callable[[], Any]) -> tuple[str | None, bool]:
    """The index's hash for this release, and whether it came from the saved copy."""
    try:
        doc = fetch_index()
    except Exception as exc:  # noqa: BLE001 - the caller refuses updates without a hash
        log.debug("self-update: the index is unavailable: %s", exc)
        return None, False
    from_cache = False
    if isinstance(doc, indexfetch.IndexResult):
        doc, from_cache = doc.data, doc.from_cache
    if not isinstance(doc, dict):
        return None, from_cache
    releases = doc.get("releases")
    entry = releases.get(info.version) if isinstance(releases, dict) else None
    entry = entry.get("x86_64") if isinstance(entry, dict) else None
    if not isinstance(entry, dict):
        return None, from_cache
    value = entry.get("sha256")
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise SelfUpdateError("the Nadare index lists a malformed checksum for this release")
    return value.lower(), from_cache


def _sums_hash(filename: str, text: str) -> str | None:
    for line in text.splitlines():
        match = _SUMS_LINE.match(line)
        if match and match.group(2) == filename:
            return match.group(1).lower()
    return None


def expected_sha256(
    info: UpdateInfo,
    *,
    fetch_sums: Callable[[str], str] | None = None,
    fetch_index: Callable[[], Any] | None = None,
) -> Expected:
    """The hash the new AppImage must have, or :class:`SelfUpdateError` when none is known.

    Only the index can supply it: the release's own ``SHA256SUMS`` sits next to the AppImage, so
    it cannot vouch for it. The sums are read only to cross-check the index; if the two disagree
    the update is refused.
    """
    urls = asset_urls(info)
    if urls is None:
        raise SelfUpdateError("this release cannot be updated in place")
    indexed, from_cache = _index_hash(info, fetch_index or _index_document)
    if not indexed:
        raise SelfUpdateError(
            "no checksum is published in the Nadare index for this release yet (or the index "
            "could not be reached); the update was not downloaded. Try again later, or download "
            "it from the release page"
        )
    try:
        listed = _sums_hash(urls.filename, (fetch_sums or _fetch_sums)(urls.sums))
    except Exception as exc:  # noqa: BLE001 - the cross-check is best effort
        log.debug("self-update: could not read %s: %s", urls.sums, exc)
        listed = None
    if listed and indexed != listed and from_cache:
        # Only the saved copy of the index was reachable; it can be up to 30 days old, so a
        # difference says nothing about the download (audit 11-30 P08 F3, #2015).
        raise SelfUpdateError(
            "the Nadare index could not be reached and its saved copy is out of date for this "
            "release; the update was not downloaded. Try again later"
        )
    if listed and indexed != listed:
        raise SelfUpdateError(
            "the release checksums disagree with the Nadare index; the update was not downloaded"
        )
    return Expected(indexed, "index")


def download_verified(
    url: str,
    dest: Path,
    sha256: str,
    *,
    allowed: Callable[[str], bool] = download_host_allowed,
    emit: Any = None,
    cancel: Any = None,
) -> Path:
    """Download ``url`` to ``dest`` and keep it only if its SHA-256 matches; mark it executable."""
    if not allowed(url):
        raise SelfUpdateError("the update is not hosted where Nadare expects it")
    try:
        download.download(
            url,
            dest,
            expected_sha256=sha256.lower(),
            redirect_allowed=allowed,
            emit=emit,
            cancel=cancel,
            # A dropped connection continues where it stopped; a .part that does not match the
            # hash is dropped and fetched again by download() (audit 11-30 P08 F4, #2015).
            resume=True,
        )
    except download.IntegrityError as exc:
        raise download.IntegrityError(
            "the downloaded file does not match its checksum, so it was not installed. "
            "It may be damaged, or it may have been changed on the way."
        ) from exc
    os.chmod(dest, 0o755)
    return dest


#: The partial download of a release AppImage, as the update flow names it beside the AppImage.
_PART_NAME = re.compile(r"\.Nadare-[^/]*-x86_64\.AppImage\.download\.part")


def drop_other_parts(folder: Path, keep: Path) -> None:
    """Remove other releases' partial downloads in ``folder``; ``keep`` is the current one.

    A failed download keeps its ``.part`` so the next try resumes; one for a release that was
    skipped would otherwise stay forever. Only regular files with that exact name shape go.
    """
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        if entry.name == keep.name or not _PART_NAME.fullmatch(entry.name):
            continue
        try:
            if entry.is_file(follow_symlinks=False):
                os.unlink(entry.path)
        except OSError:
            pass


def verify_signature(urls: AssetUrls, path: Path) -> None:
    """Refuse ``path`` unless the release's ``.asc`` is the release key's signature over it.

    The hash came from the index, which is not signed: only this check ties the file to the key
    that signs Nadare's releases (#1209 P0-1). A release without a signature is not installed
    in place; the user is sent to the release page instead.
    """
    from . import releasesig

    try:
        text = _fetch_sums(urls.signature)
    except (SelfUpdateError, download.DownloadError, OSError) as exc:
        raise SelfUpdateError(
            "this release has no signature Nadare can check, so it was not installed. "
            "Download it from the release page instead."
        ) from exc
    try:
        releasesig.verify_detached(path, text)
    except (releasesig.SignatureError, OSError) as exc:
        raise SelfUpdateError(
            f"the download is not signed with Nadare's release key ({exc}), so it was not "
            "installed. It may have been changed on the way."
        ) from exc


def _install_name(target: Path, filename: str) -> str:
    """File name to write the update to: keep renamed non-.AppImage files in place (#2478)."""
    if target.name.endswith(".AppImage"):
        return filename
    return target.name


def install_update(new: Path, target: Path, filename: str, *, sha256: str | None = None) -> Path:
    """Put ``new`` next to ``target`` under ``filename``; keep the old file as ``*.previous``.

    The running AppImage stays valid after being renamed (Linux keeps the open file), so
    nothing is copied. If the new file cannot be moved into place the old one is put back.

    A desktop or Steam shortcut made earlier holds the old file's exact path, so that path (and
    any older link left by a former update) becomes a relative link to the new file: the
    shortcut keeps starting Nadare (#869). A folder that refuses links just loses that nicety.
    Files whose name does not end in ``.AppImage`` (such as Gear Lever's ``nadare.appimage``)
    are replaced in place under their current name (#2478).
    """
    dest = target.with_name(_install_name(target, filename))
    backup = target.with_name(target.name + BACKUP_SUFFIX)
    if sha256 is not None and _sha256_file(new) != sha256.lower():
        # Checked again just before the swap: the file may have changed since the download
        # was verified (#811).
        raise SelfUpdateError("the downloaded file changed after it was checked; not installed")
    os.chmod(new, 0o755)
    # Every step leaves ``target`` starting Nadare, even if the process is killed between
    # steps (#1471): the backup is a second name for the old file (or a copy), the new file
    # arrives with one atomic rename, and only then does the old path become a link to it.
    try:
        _keep_backup(target, backup)
    except OSError as exc:
        raise SelfUpdateError(f"could not set the old version aside: {exc}") from exc
    try:
        os.replace(new, dest)
    except OSError as exc:
        raise SelfUpdateError(f"could not put the new version in place: {exc}") from exc
    if dest != target:
        _leave_links(target, dest)
    _write_receipt(backup, dest)
    return dest


def _write_receipt(backup: Path, dest: Path) -> None:
    """Remember which backup this update made, so cleanup never guesses by name (#1478)."""
    try:
        path = paths.state_dir() / RECEIPT
        text = json.dumps({"backup": str(backup), "new": str(dest)})
        atomicfile.write(path, text, make_parent=True)  # P08 F10: a crash never leaves half
    except OSError as exc:
        log.debug("self-update: could not record the backup: %s", exc)


def _keep_backup(target: Path, backup: Path) -> None:
    """Make ``backup`` the current ``target`` without ever removing ``target``.

    A hard link costs nothing; a folder that refuses links gets a copy. Either is built under a
    temporary name and renamed over an older backup in one step.
    """
    with tempfile.TemporaryDirectory(prefix=".nadare-backup-", dir=target.parent) as work:
        staged = Path(work) / "previous"
        try:
            os.link(target, staged)
        except OSError:
            shutil.copy2(target, staged)
        os.replace(staged, backup)


def _sha256_file(path: Path) -> str:
    try:
        return download.hash_file(path)["sha256"]
    except OSError as exc:
        raise SelfUpdateError(f"could not read the download: {exc}") from exc


def _leave_links(old: Path, dest: Path) -> None:
    """Make ``old``, and every link in its folder that led to it, point at ``dest``."""
    records = updatelinks.load()
    stale = [old]
    try:
        for entry in old.parent.iterdir():
            if entry != old and entry.is_symlink() and entry.name != dest.name:
                if os.path.normpath(os.readlink(entry)) in (old.name, str(old)):
                    stale.append(entry)
    except OSError:
        pass
    for path in stale:
        # Repoint all former aliases as before, but only retain ownership of known links.
        previous = records.get(str(path))
        owned = path == old or updatelinks.matches(path, previous)
        token = None
        try:
            # A fixed <AppImage>.link name could belong to the user. Stage in a
            # private directory on the same filesystem so replacement stays atomic.
            with tempfile.TemporaryDirectory(prefix=".nadare-link-", dir=path.parent) as work:
                temp = Path(work) / "launcher"
                os.symlink(dest.name, temp)
                if owned:
                    token = updatelinks.remember(temp, path)
                os.replace(temp, path)
            updatelinks.forget(records.pop(str(path), None))
            if token:
                records[str(path)] = token
        except OSError:
            updatelinks.forget(token)
            log.debug("self-update: could not leave a link at %s", path, exc_info=True)
            if path == old:
                # No links in this folder: the old name goes, as before #1471 (its file is
                # kept as the backup); otherwise a FAT drive would hold a third full copy.
                try:
                    os.unlink(old)
                except OSError:
                    log.debug("self-update: could not remove %s", old, exc_info=True)

    updatelinks.save(records)


def _cleanup_recorded(running: Path) -> None:
    """Remove the backup the last update recorded, once its new file is the one running."""
    path = paths.state_dir() / RECEIPT
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
        backup, new = Path(str(note["backup"])), Path(str(note["new"]))
    except (OSError, ValueError, KeyError, TypeError):
        return
    real = Path(os.path.realpath(running))  # a shortcut may start it through the old link
    if Path(os.path.realpath(new)) != real:
        return  # the old version runs again (a bad update): its backup is still the way back
    keep = real.name + BACKUP_SUFFIX  # a same-name update keeps its backup (the way back)
    # Only a backup this update could have made: beside the new file, named *.previous.
    if backup.parent == real.parent and backup.name.endswith(BACKUP_SUFFIX):
        if backup.name != keep and not backup.is_symlink() and backup.is_file():
            try:
                backup.unlink()
            except OSError:
                log.debug("self-update: could not remove %s", backup)
                return
    try:
        path.unlink()
    except OSError:
        pass


def cleanup_previous(running: Path) -> None:
    """Delete the kept ``*.previous`` copy of an older version once the new one has started.

    Only the backup the update's receipt names goes; any other ``*.previous`` in the folder is
    not this update's to remove (audit 11-30 P08 F5, #2015).
    """
    _cleanup_recorded(running)
    if _only_this_user_controls(running):
        updatelinks.tidy(running)


#: What the restart helper runs: wait (at most 30 s) for the old process to exit, then start
#: the new file. $0 is the new AppImage, $1 the old pid, the rest its arguments.
_RESTART_SCRIPT = (
    'pid="$1"; shift; n=0; '
    'while kill -0 "$pid" 2>/dev/null && [ "$n" -lt 150 ]; do sleep 0.2; n=$((n+1)); done; '
    'exec "$0" "$@"'
)


def restart_command(
    new: Path, env: Mapping[str, str], *, pid: int | None = None
) -> tuple[list[str], dict[str, str]]:
    """The command (and a clean environment) that starts ``new`` once this process is gone.

    It waits for ``pid`` (this process) to exit instead of sleeping a fixed time: Nadare allows
    one running instance, and a second start while this one is still shutting down would just
    hand over to it and exit, leaving no window at all.
    """
    clean = {key: value for key, value in env.items() if key not in _APPIMAGE_ENV}
    # Started with --appimage-extract-and-run (no FUSE): the runtime consumes the flag, so only
    # the extracted APPDIR shows it. Start the new file the same way, or it cannot mount itself
    # and the restart ends with no window and no error.
    if Path(env.get("APPDIR", "")).name.startswith("appimage_extracted_"):
        clean["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    waiting_for = os.getpid() if pid is None else pid
    argv = ["/bin/sh", "-c", _RESTART_SCRIPT, str(new), str(waiting_for), "gui"]
    return argv, clean


def restart(new: Path) -> None:
    """Start ``new`` detached; the caller quits Nadare right after."""
    argv, env = restart_command(new, os.environ)
    subprocess.Popen(  # noqa: S603 - fixed argv built above
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    log.info("self-update: started %s", new)
    sys.stdout.flush()


__all__ = [
    "AssetUrls",
    "Expected",
    "SelfUpdateError",
    "MANAGED",
    "NOT_APPIMAGE",
    "NOT_WRITABLE",
    "NO_ASSET",
    "SHARED_FOLDER",
    "appimage_target",
    "asset_urls",
    "cleanup_previous",
    "download_host_allowed",
    "download_only_reason",
    "download_verified",
    "expected_sha256",
    "verify_signature",
    "why_not_replaceable",
    "install_update",
    "restart",
    "restart_command",
]
