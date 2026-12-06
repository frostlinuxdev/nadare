# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for gfl2."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import directdl
from ..directdl import require_https
from . import Fetch, default_fetch

FLEX_URL = "https://gf2-launcher-us.sunborngame.com/flexible_config"
#: The Haoplay global build publishes the same flexible config on its own host.
HAOPLAY_FLEX_URL = "https://gf2-launcher-intl.haoplay.com/flexible_config"
DATA_DIR = "GF2_Exilium_Data/LocalCache/Data/"
BUNDLES_DIR = DATA_DIR + "AssetBundles_Windows/"
GAME_CONFIG_PATH = DATA_DIR + "GameConfig.cfg"
ARCHIVE_NAME = "GF2_Exilium_Origin.zip"

#: The voice languages Sunborn's launcher offers, as their ``.gf`` file name prefix (#2080).
_VOICE_PREFIXES = {"cn": "CN", "jp": "JP", "kr": "KR"}
#: Numeric ``AvgVoiceKey`` values written to ``GameConfig.cfg`` by Sunborn's launcher (#2125).
_VOICE_CONFIG_VALUES = {"cn": "0", "jp": "1", "kr": "2"}
#: Sunborn's own launcher defaults to Japanese; most players outside CN use it.
DEFAULT_VOICE = "jp"


def write_voice_config(install_dir: Path | str, voice: str) -> bool:
    """Set ``AvgVoiceKey`` in ``GameConfig.cfg`` to the chosen voice language (#2125).

    Creates ``GameConfig.cfg`` if absent and preserves all other keys, values (including
    those containing ``:``), and line endings. Returns ``False`` without touching disk when
    ``voice`` does not name a single language (e.g. ``"all"``).
    """
    code = _VOICE_CONFIG_VALUES.get(voice_of(voice))
    if code is None:
        return False
    cfg = directdl._safe_destination_path(Path(install_dir), GAME_CONFIG_PATH, directory=False)
    newline = "\n"
    lines: list[str] = []
    if cfg.exists():
        raw = cfg.read_bytes().decode("utf-8", "replace")
        if "\r\n" in raw:
            newline = "\r\n"
        lines = raw.splitlines()
    entry = f"AvgVoiceKey:{code}"
    updated: list[str] = []
    replaced = False
    for line in lines:
        key, sep, _val = line.partition(":")
        if sep and key == "AvgVoiceKey":
            if not replaced:
                updated.append(entry)
                replaced = True
        else:
            updated.append(line)
    if not replaced:
        updated.append(entry)
    payload = newline.join(updated) + newline
    cfg.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg.with_name(f"{cfg.name}.nadare-tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload.encode("utf-8"))
        os.replace(tmp, cfg)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return True


def voice_of(value: object) -> str:
    """The voice language ``value`` names, or ``""`` when it is not one the game ships.

    ``""`` means no filtering: every voice is downloaded, as before #2080, so a hand-edited
    or newer value can never leave the game without the voice the player had.
    """
    text = str(value or "").strip().lower()
    return text if text in _VOICE_PREFIXES else ""


def _voice_prefix(name: str) -> str | None:
    """The voice pack a ``.gf`` archive belongs to; ``None`` for every other file.

    Voice archives are named ``CN…``/``JP…``/``KR…`` plus a hash; the shared SFX/BGM
    archives have no prefix and are downloaded with every language. A hash is lowercase hex,
    so its first two letters can never spell a voice prefix.
    """
    base = name.rsplit("/", 1)[-1]
    if not base.lower().endswith(".gf"):
        return None
    prefix = base[:2].upper()
    return prefix if prefix in _VOICE_PREFIXES.values() else None


def _loads(data: bytes | str, what: str) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except (ValueError, TypeError) as exc:
        raise directdl.DirectError(f"invalid JSON in {what}") from exc
    if not isinstance(value, dict):
        raise directdl.DirectError(f"unexpected JSON in {what}")
    return value


def _field(obj: dict[str, Any], key: str) -> Any:
    value = obj.get(key)
    if value is None:
        raise directdl.DirectError(f"missing {key!r} in flexible config")
    return value




def _join(base: str, *parts: str) -> str:
    return base.rstrip("/") + "/" + "/".join(part.strip("/") for part in parts)


def _int(value: Any) -> int:
    try:
        return int(value)
    except (ValueError, TypeError) as exc:
        raise directdl.DirectError(f"invalid size: {value!r}") from exc


def resolve(
    fetch: Fetch | None = None,
    *,
    flex_url: str = FLEX_URL,
    game_tag: str = "gfl2",
    client_only: bool = False,
    voice: str = DEFAULT_VOICE,
) -> directdl.Plan:
    """One plan for ``game_tag``: the client, the shared files and one voice language.

    ``voice`` is ``cn``, ``jp`` or ``kr``; a value the game does not ship downloads every
    voice (the behaviour before #2080), so an old or hand-edited setting still gets a voice.
    """
    fetch = fetch or default_fetch
    doc = _loads(fetch(flex_url, None), "flexible config")
    if "code" in doc and str(doc["code"]) != "0":
        raise directdl.DirectError(f"flexible config error: {doc.get('msg', doc['code'])}")
    data = _field(doc, "data")
    if not isinstance(data, dict):
        raise directdl.DirectError("unexpected 'data' in flexible config")
    flexible = _field(data, "flexible_config")
    if not isinstance(flexible, dict):
        raise directdl.DirectError("unexpected 'flexible_config' in flexible config")
    plug_value = _field(flexible, "nexon_plug")
    if isinstance(plug_value, str):
        plug = _loads(plug_value, "nexon_plug")
    elif isinstance(plug_value, dict):
        plug = plug_value
    else:
        raise directdl.DirectError("unexpected 'nexon_plug' in flexible config")

    version = str(_field(plug, "ab_resource_version"))
    client_version = str(_field(plug, "game_client_version"))
    resource_version = version.rsplit(".", 1)[-1]
    cdn = require_https(_field(plug, "ab_resource_addr"), "ab_resource_addr")
    download_addr = require_https(_field(plug, "game_download_addr"), "game_download_addr")

    version_url = _join(cdn, "AssetBundles_Windows", resource_version, "Version.txt")
    version_data = b"" if client_only else fetch(version_url, None)

    files: list[directdl.RemoteFile] = []
    rows: list[tuple[str, str, str, str]] = []
    for line in version_data.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line or "#" not in line:
            continue
        parts = line.split("#")
        if len(parts) < 4:
            raise directdl.DirectError(f"malformed Version.txt line: {line!r}")
        rows.append((parts[0], parts[1], parts[2], parts[3]))

    wanted = _VOICE_PREFIXES.get(voice_of(voice), "")
    if wanted:
        prefixes = [_voice_prefix(name) for name, _md5, _size, _ver in rows]
        if wanted in prefixes:  # this build lists the pack: drop the other two
            rows = [
                row
                for row, prefix in zip(rows, prefixes, strict=True)
                if prefix in (None, wanted)
            ]

    client_archive = directdl.Archive(
        name=directdl.safe_relative_path(ARCHIVE_NAME),
        source=directdl.RemoteFile(
            path=directdl.safe_relative_path(ARCHIVE_NAME),
            url=require_https(_join(download_addr, client_version, ARCHIVE_NAME), "archive URL"),
        ),
        stream=True,
    )
    archives: list[directdl.Archive] = [client_archive]

    for name, md5, size, ver in rows:
        rel = name.removeprefix("{0}/").lstrip("/")
        url = require_https(
            _join(cdn, "AssetBundles_Windows", ver, quote(rel, safe="/")), "asset URL"
        )
        if rel.lower().endswith(".gf"):
            # Sunborn's launcher extracts every .gf ZIP into AssetBundles_Windows/ and removes
            # the archive afterwards; using directdl.Archive records the extracted members so
            # verify/repair/prune track them (#2125).
            archives.append(
                directdl.Archive(
                    name=directdl.safe_relative_path(BUNDLES_DIR + rel),
                    source=directdl.RemoteFile(
                        path=directdl.safe_relative_path(rel),
                        url=url,
                        size=_int(size),
                        md5=md5,
                    ),
                    unwrap=("zip",),
                    dest_prefix=BUNDLES_DIR,
                )
            )
        else:
            dest = directdl.safe_relative_path(BUNDLES_DIR + rel)
            files.append(
                directdl.RemoteFile(path=dest, url=url, size=_int(size), md5=md5)
            )

    if not client_only:
        version_dest = directdl.safe_relative_path(DATA_DIR + "Version_D.txt")
        files.append(
            directdl.RemoteFile(
                path=version_dest,
                url=version_url,
                size=len(version_data),
                md5=hashlib.md5(version_data).hexdigest(),
            )
        )

    return directdl.Plan(
        game_tag=game_tag,
        # The client archive has its own version: a client-only update must change this too, or the
        # installed version still reads as current (#866).
        version=f"{version}+client-{client_version}",
        files=tuple(files),
        archives=tuple(archives),
        exe="GF2_Exilium.exe",
        # #1825: Version.txt is the whole asset set; a client-only plan lists none of it.
        prune_files=not client_only,
    )


def resolve_haoplay(fetch: Fetch | None = None, *, voice: str = DEFAULT_VOICE) -> directdl.Plan:
    """The Haoplay global build: the client and the full game data, from Haoplay's CDN."""
    return resolve(fetch, flex_url=HAOPLAY_FLEX_URL, game_tag="gfl2-haoplay", voice=voice)
