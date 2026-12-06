# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Which voice packs a HoYo game installs, and the list that tells the game (#1946).

Genshin Impact, Honkai: Star Rail and Zenless Zone Zero ship one audio download per voice
language. A profile chooses any non-empty set of them; the default is English alone, which is
what every install got before. The game offers only the dubs its own language list names, so
after a sync that list is rewritten to name exactly the installed packs. The file names, the
language names and the CRLF line ends are as the publisher's Windows launcher writes them.
Honkai Impact 3rd has no voice downloads and no list.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import atomicfile

log = logging.getLogger(__name__)

#: The profile key holding the chosen set (a list of the codes below).
OPTION_KEY = "hoyo_voices"
#: Every voice language the publisher offers, in the order plans and the list use.
LANGUAGES: tuple[str, ...] = ("zh-cn", "en-us", "ja-jp", "ko-kr")
#: What an install gets when the profile chose nothing: English alone, as before #1946.
DEFAULT: tuple[str, ...] = ("en-us",)
#: Settings labels, one per language.
LABELS: tuple[tuple[str, str], ...] = (
    ("Chinese", "zh-cn"),
    ("English", "en-us"),
    ("Japanese", "ja-jp"),
    ("Korean", "ko-kr"),
)
#: The names the game's language list uses.
LIST_NAMES: dict[str, str] = {
    "zh-cn": "Chinese",
    "en-us": "English(US)",
    "ja-jp": "Japanese",
    "ko-kr": "Korean",
}
#: The game's language list, relative to the game folder, per game tag.
LIST_FILES: dict[str, str] = {
    "genshin": "GenshinImpact_Data/Persistent/audio_lang_14",
    "hsr": "StarRail_Data/Persistent/AudioLaucherRecord.txt",
    "zzz": "ZenlessZoneZero_Data/Persistent/audio_lang_launcher",
    "petit-planet": "PetitPlanet_Data/Persistent/audio_lang",
}
#: A list larger than this is not one Nadare wrote; it is replaced, never read whole.
_MAX_LIST_BYTES = 4096


def chosen(value: Any) -> tuple[str, ...]:
    """The saved setting as a set in :data:`LANGUAGES` order; ``None`` means the default.

    A list or a comma-separated string is accepted; unknown codes are dropped, so the result
    may be empty, which callers refuse.
    """
    if value is None:
        return DEFAULT
    if isinstance(value, str):
        items: Iterable[Any] = value.split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = value
    else:
        return ()
    wanted = {str(item).strip().lower() for item in items if isinstance(item, str)}
    return tuple(code for code in LANGUAGES if code in wanted)


def installed(plan: Any) -> tuple[str, ...]:
    """The voice languages ``plan`` installs, read from its Sophon package names."""
    found: set[str] = set()
    for package in getattr(plan, "sophon", ()) or ():
        _base, sep, field = str(getattr(package, "name", "") or "").partition("-audio-")
        if sep and field in LIST_NAMES:
            found.add(field)
    return tuple(code for code in LANGUAGES if code in found)


def list_file(game_tag: str) -> str | None:
    """The game's language list, relative to its folder, or ``None`` for a game without one."""
    return LIST_FILES.get(str(game_tag))


def write_list(
    install_dir: Path | str,
    game_tag: str,
    languages: Iterable[str],
    *,
    previously_owned: Iterable[str] | None = None,
) -> bool:
    """Make the game's language list name ``languages``; ``True`` when it was written.

    The file is rewritten in full. A name Nadare listed before and no longer installs is
    dropped (its files went with its receipt), and so is a line Nadare cannot read. A name
    Nadare never listed stays: the game or the official launcher fetched that dub, Nadare holds
    no receipt for it and never deletes its files, and unlisting it would make the game fetch it
    all again (#2257). On an install from before #2257 with no record yet, the languages Nadare
    holds Sophon receipts for count as Nadare's (#2269). A link at the list's path is replaced,
    never followed. An empty set writes nothing.
    """
    relative = list_file(game_tag)
    mine = {code for code in LANGUAGES if code in set(languages)}
    if relative is None or not mine:
        return False
    root = Path(install_dir)
    path = root / relative
    record = root / _RECORD_DIR / f"voice-list-{game_tag}"
    if _linked_folder(root, path.parent) or _linked_folder(root, record.parent):
        log.info("%s: not writing %s: a folder on its path is a link", game_tag, relative)
        return False
    listed = _codes(_current(path))
    recorded = _current(record)
    if recorded is None:
        owned = set(receipt_languages(root, game_tag))
        if previously_owned:
            owned |= {code for code in previously_owned if code in LIST_NAMES}
    else:
        owned = _codes(recorded, names=False)
    kept = listed - owned
    codes = [code for code in LANGUAGES if code in mine | kept]
    payload = "".join(f"{LIST_NAMES[code]}\r\n" for code in codes).encode("utf-8")
    remembered = "".join(f"{code}\n" for code in LANGUAGES if code in mine).encode("utf-8")
    wrote = _current(path) != payload
    if wrote:
        atomicfile.write(path, payload, mode=0o644, make_parent=True)
    if _current(record) != remembered:
        atomicfile.write(record, remembered, mode=0o644, make_parent=True)
    return wrote


def receipt_languages(install_dir: Path | str, game_tag: str) -> tuple[str, ...]:
    """Voice languages Nadare holds a Sophon receipt for in ``install_dir`` (#2269)."""
    root = Path(install_dir)
    state = root / _RECORD_DIR
    if _linked_folder(root, state):
        return ()
    prefix = f"sophon-{game_tag}-"
    found: set[str] = set()
    try:
        entries = list(os.scandir(state))
    except OSError:
        return ()
    for entry in entries:
        name = entry.name
        if not name.startswith(prefix):
            continue
        if name.endswith(".files"):
            pkg = name[len("sophon-") : -len(".files")]
        elif name.endswith(".done"):
            pkg = name[len("sophon-") : -len(".done")]
        else:
            continue
        _base, sep, tail = pkg.partition("-audio-")
        if not sep:
            continue
        for code in LANGUAGES:
            if tail == code or tail.startswith(f"{code}-"):
                found.add(code)
                break
    return tuple(code for code in LANGUAGES if code in found)


#: Where Nadare remembers which names it put in the list, inside the game folder (#2257).
_RECORD_DIR = ".nadare"


def _codes(raw: bytes | None, *, names: bool = True) -> set[str]:
    """The language codes in a list (``names``: the game's names) or in Nadare's record."""
    if not raw:
        return set()
    by_name = {name: code for code, name in LIST_NAMES.items()}
    found: set[str] = set()
    for line in raw.decode("utf-8", "replace").lstrip("\ufeff").splitlines():
        item = line.strip()
        code = by_name.get(item) if names else item
        if code in LIST_NAMES:
            found.add(code)
    return found


def _linked_folder(root: Path, folder: Path) -> bool:
    """Whether a folder between ``root`` and ``folder`` that exists is a symlink."""
    current = folder
    while current != root and root in current.parents:
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                return True
        except FileNotFoundError:
            pass
        except OSError:
            return True
        current = current.parent
    return False


def _current(path: Path) -> bytes | None:
    """The list's bytes, or ``None`` when it is absent, a link or not a small regular file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_LIST_BYTES:
            return None
        return os.read(fd, _MAX_LIST_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)


__all__ = [
    "DEFAULT",
    "LABELS",
    "LANGUAGES",
    "LIST_FILES",
    "LIST_NAMES",
    "OPTION_KEY",
    "chosen",
    "installed",
    "list_file",
    "receipt_languages",
    "write_list",
]
