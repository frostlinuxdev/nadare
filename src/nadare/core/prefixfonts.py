# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Put WuWa's fonts in its prefix without winetricks (#2400).

The runner's WuWa fix installs ``sourcehansans``, ``fakechinese`` and ``corefonts`` through
winetricks. Inside the Flatpak 32-bit programs run in Proton's WoW64 mode; winetricks drops
``WINEARCH`` and its 32-bit regedit then fails on the direct (Sandbox) path, and the Flatpak has
no ``cabextract`` for ``corefonts`` at all. Nadare does the first two itself, the way winetricks
does them, and records all three verbs in the prefix's winetricks logs: the fix then finds them
installed and runs no winetricks. ``corefonts`` is recorded as forced: Proton already ships Arial,
Courier New, Georgia and Times New Roman in every prefix.

Only while the prefix's wineserver is not running: a running one writes its own copy of
``user.reg`` back over any change.
"""

from __future__ import annotations

import logging
import os
import zipfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

from . import atomicfile, download, process, winereg

log = logging.getLogger(__name__)

#: The archive winetricks' ``sourcehansans`` verb downloads, with its pinned checksum.
SOURCE_HAN_URL = (
    "https://github.com/adobe-fonts/source-han-sans/releases/download/2.004R/SourceHanSans.ttc.zip"
)
SOURCE_HAN_SHA256 = "6f59118a9adda5a7fe4e9e6bb538309f7e1d3c5411f9a9d32af32a79501b7e4f"
SOURCE_HAN_SIZE = 95184312
_MEMBER = "SourceHanSans.ttc"
_FONT_FILE = "sourcehansans.ttc"

#: ``fakechinese``: the Chinese font names Windows programs ask for, and their stand-in.
_SC = "Source Han Sans SC"
_TC = "Source Han Sans TC"
REPLACEMENTS = {
    "Dengxian": _SC,
    "FangSong": _SC,
    "KaiTi": _SC,
    "Microsoft YaHei": _SC,
    "Microsoft YaHei UI": _SC,
    "NSimSun": _SC,
    "SimHei": _SC,
    "SimKai": _SC,
    "SimSun": _SC,
    "SimSun-ExtB": _SC,
    "DFKai-SB": _TC,
    "Microsoft JhengHei": _TC,
    "Microsoft JhengHei UI": _TC,
    "MingLiU": _TC,
    "PMingLiU": _TC,
    "MingLiU-ExtB": _TC,
    "PMingLiU-ExtB": _TC,
}
_REPLACEMENTS_KEY = "Software\\Wine\\Fonts\\Replacements"

_LOG = "winetricks.log"
_FORCED = "winetricks.log.forced"

_GITHUB_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)

Fetch = Callable[[str, Path, str, int], object]


def _github_only(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and any(
        host == h or host.endswith("." + h) for h in _GITHUB_HOSTS
    )


def github_fetch(url: str, dest: Path, sha256: str, size: int, *, emit=None, cancel=None):
    return download.download(
        url,
        dest,
        expected_sha256=sha256,
        expected_size=size,
        resume=False,
        redirect_allowed=_github_only,
        emit=emit,
        cancel=cancel,
    )


def _default_busy(prefix: Path) -> bool:
    return bool(process.prefix_pids(prefix))


def _read_log(path: Path) -> list[str]:
    try:
        text = atomicfile.read_regular_text(path, errors="replace")
    except FileNotFoundError:
        return []
    except OSError as exc:
        log.warning("prefix fonts: not reading %s: %s", path, exc)
        return []
    return text.split()


def _installed(prefix: Path) -> set[str]:
    return set(_read_log(prefix / _LOG)) | set(_read_log(prefix / _FORCED))


def _record(path: Path, verb: str) -> None:
    """Append ``verb`` to a winetricks log; a link at its place is replaced, not followed."""
    words = _read_log(path)
    if verb in words:
        return
    atomicfile.write(path, "".join(f"{w}\n" for w in (*words, verb)))


def _install_source_han(prefix: Path, fonts: Path, cache: Path, fetch: Fetch) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / "SourceHanSans.ttc.zip"
    try:
        fetch(SOURCE_HAN_URL, archive, SOURCE_HAN_SHA256, SOURCE_HAN_SIZE)
        target = fonts / _FONT_FILE
        tmp = fonts / f".{_FONT_FILE}.nadare-tmp"
        try:
            with zipfile.ZipFile(archive) as zf:
                try:
                    member = zf.getinfo(_MEMBER)
                except KeyError:
                    raise OSError(f"{_MEMBER} is not in the downloaded archive") from None
                tmp.unlink(missing_ok=True)
                with zf.open(member) as src, open(tmp, "xb") as dst:
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
            # os.replace swaps a link at the target for the file instead of writing through it.
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    except zipfile.BadZipFile as exc:
        raise OSError(f"the font archive is damaged: {exc}") from exc
    finally:
        archive.unlink(missing_ok=True)


def ensure_cjk_fonts(
    prefix: Path | str,
    *,
    cache: Path,
    fetch: Fetch | None = None,
    busy: Callable[[Path], bool] | None = None,
) -> list[str]:
    """Install WuWa's fonts into ``prefix``; return the verbs this call recorded.

    Does nothing before Proton has made the prefix (no ``user.reg``) or while it runs.
    A failed download raises (``OSError``) with nothing recorded; the caller logs it.
    """
    prefix = Path(prefix)
    fonts = prefix / "drive_c" / "windows" / "Fonts"
    if not (prefix / "user.reg").is_file() or not fonts.is_dir():
        return []
    if (busy or _default_busy)(prefix):
        log.info("prefix fonts: %s is running, fonts are added at the next launch", prefix)
        return []
    have = _installed(prefix)
    done: list[str] = []
    if "sourcehansans" not in have:
        _install_source_han(prefix, fonts, cache, fetch or github_fetch)
        _record(prefix / _LOG, "sourcehansans")
        done.append("sourcehansans")
    if "fakechinese" not in have:
        for name, value in REPLACEMENTS.items():
            winereg.set_user_value(prefix, _REPLACEMENTS_KEY, name, value)
        _record(prefix / _LOG, "fakechinese")
        done.append("fakechinese")
    if "corefonts" not in have:
        _record(prefix / _FORCED, "corefonts")
        done.append("corefonts")
    if done:
        log.info("prefix fonts: recorded %s in %s", ", ".join(done), prefix)
    return done


__all__ = ["REPLACEMENTS", "SOURCE_HAN_SHA256", "SOURCE_HAN_URL", "ensure_cjk_fonts"]
