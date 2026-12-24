# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Signed tested-runner pins. Lookups are local; only refresh() uses the network.

The saved signed body doubles as the replay watermark. A failed refresh keeps the
last accepted body usable, so a replayed or older file (or an outage) cannot drop a
user back to the built-in floor. Atomic replacement and a process lock make both
successful fetches and failures subject to the same six-hour backoff.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import __version__
from . import atomicfile, hosting, indexfetch, paths, signeddoc, updatecheck
from .gameversion import base_version

log = logging.getLogger("nadare.runners")
REFRESH_SECONDS = 6 * 3600
#: How long Play waits for a check that is due (:func:`start_check`), in seconds.
PLAY_WAIT = 3.0
# Allow for JSON string escaping of the 64 KiB body, 16 KiB signature,
# duplicated skipped family names and failure details, including older ASCII saves.
_MAX_STATE_BYTES = 1024 * 1024
_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_VERIFIED_CACHE: tuple[bytes, tuple[dict | None, dict[str, dict]]] | None = None


@dataclass(frozen=True)
class Change:
    family: str
    previous_tag: str
    tag: str
    critical: bool
    #: The one game (backend kind) whose build moved; empty for a family's recommendation (#2609).
    kind: str = ""


def cache_path() -> Path:
    """Keep the replay watermark in state, separate from disposable download caches."""
    source = hashlib.sha256(" ".join(hosting.index_bases()).encode()).hexdigest()[:16]
    return paths.state_dir() / "runner-index" / f"{source}.json"


def _read() -> dict:
    try:
        raw = cache_path().read_bytes()
        if len(raw) > _MAX_STATE_BYTES:
            return {}
        state = json.loads(raw)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _asset(spec, tag: str, file_name: Any = None) -> str:
    """The archive name for ``tag``: the entry's ``file``, else the built-in derivation."""
    if not spec.tested or not spec.pinned_asset:
        raise ValueError("family has no built-in pin")
    if file_name is not None:
        name = plain_file_name(file_name)
        if tag not in name:
            raise ValueError("runner file does not name its tag")
        return name
    name = spec.pinned_asset[0].replace(spec.tested[0], tag)
    if not re.fullmatch(spec.asset, name) or tag not in name:
        raise ValueError("invalid runner tag")
    return name


#: Archive types a manifest ``file`` may name.
_ARCHIVE_SUFFIXES = (".tar.gz", ".tar.xz", ".tar.zst")


def plain_file_name(value: Any) -> str:
    """A safe manifest ``file`` value, or ``ValueError``.

    The name becomes one path component under the download cache, so it must not be able
    to leave that folder. It must also be a runner archive.
    """
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 200
        or "/" in value
        or "\0" in value
        or ".." in value
        or value.startswith(".")
        or not value.endswith(_ARCHIVE_SUFFIXES)
    ):
        raise ValueError("invalid runner file name")
    return value


def _numbers(tag: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", tag))


def version_key(tag: str) -> tuple[tuple[int, ...], int, int]:
    """Order numbered prereleases before their final, retaining runner build numbers."""
    prerelease = re.search(r"[-._]?(alpha|beta|preview|pre|rc)[-._]?(\d*)$", tag, re.I)
    if prerelease:
        stage = {"alpha": 0, "beta": 1, "preview": 2, "pre": 2, "rc": 3}
        return (_numbers(tag[:prerelease.start()]), stage[prerelease[1].lower()],
                int(prerelease[2] or 0))
    return _numbers(tag), 4, 0


def _verified(envelope: Any) -> tuple[dict, list[str], list[str]]:
    from .runners import RUNNERS

    doc, _digest = signeddoc.open_envelope(envelope)
    if not isinstance(doc, dict) or type(doc.get("epoch")) is not int or doc["epoch"] < 1:
        raise ValueError("invalid epoch")
    rows = doc.get("runners")
    if not isinstance(rows, dict) or not rows:
        raise ValueError("invalid runner families")
    # A newer manifest may name a family this app does not have, or carry a tag older
    # than a newer app's built-in pin (#1903): skip those entries and still apply the
    # rest. Any schema problem with a known family rejects the whole file.
    skipped = sorted(set(rows) - set(RUNNERS))
    below_floor: list[str] = []
    known: dict[str, dict] = {}
    for family, row in rows.items():
        if family not in RUNNERS:
            continue
        spec = RUNNERS[family]
        _check_row(spec, row)
        if version_key(row["tag"]) < version_key(spec.tested[0]):
            below_floor.append(family)
            continue
        known[family] = row
    below_floor.sort()
    games = _verified_games(doc.get("games", {}))
    _one_build_per_tag(known, games)
    return {**doc, "runners": known, "games": games}, skipped, below_floor


def _check_row(spec, row: Any) -> None:
    """Raise unless ``row`` is a well-formed build of ``spec``'s family.

    A row at the built-in pin's version must be exactly the built-in build.
    """
    if not isinstance(row, dict):
        raise ValueError("invalid runner entry")
    tag = row["tag"]
    if not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", tag):
        raise ValueError("invalid tag")
    _asset(spec, tag, row.get("file"))
    digest = row["sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("invalid sha256")
    if type(row["size"]) is not int or row["size"] <= 0:
        raise ValueError("invalid archive size")
    published = datetime.fromisoformat(row["published_at"].replace("Z", "+00:00"))
    if published.tzinfo is None:
        raise ValueError("published_at needs a timezone")
    tested = row["tested"]
    if not isinstance(tested, dict) or type(tested.get("yes")) is not bool:
        raise ValueError("invalid test result")
    if not isinstance(tested.get("date"), str):
        raise ValueError("invalid test date")
    date.fromisoformat(tested["date"])
    if tested["yes"] or "report" in tested:
        report = urlparse(str(tested.get("report") or ""))
        if report.scheme != "https" or not report.hostname:
            raise ValueError("invalid test report link")
    if type(row.get("critical", False)) is not bool:
        raise ValueError("invalid critical flag")
    if "min_nadare" in row and updatecheck.version_key(row["min_nadare"]) is None:
        raise ValueError("invalid min_nadare")
    if "previous_tag" in row and not isinstance(row["previous_tag"], str):
        raise ValueError("invalid previous tag")
    floor, floor_hash = spec.tested
    if version_key(tag) == version_key(floor) and (
        tag != floor
        or digest != floor_hash
        or row["size"] != spec.pinned_asset[1]
        or (row.get("file") is not None and row["file"] != spec.pinned_asset[0])
    ):
        raise ValueError("manifest changes the built-in pin")


def game_kinds() -> frozenset[str]:
    """Backend kinds that are one game each, so an entry can name them (#2609).

    Generic Wine games share one kind and always follow the family's pin.
    """
    from .runners import PROTON_DEFAULT_BACKENDS

    return PROTON_DEFAULT_BACKENDS - {"wine"}


def _verified_games(games: Any) -> dict[str, dict[str, dict]]:
    """The per-game rows, ``{kind: {family: row}}``, for the games and families known here.

    Unlike a family row, a ``hold`` row may be older than the built-in pin.
    """
    from .runners import RUNNERS

    if not isinstance(games, dict):
        raise ValueError("invalid games part")
    kinds = game_kinds()
    known: dict[str, dict[str, dict]] = {}
    for kind, rows in games.items():
        if kind not in kinds:
            continue  # a game a newer Nadare added
        if not isinstance(rows, dict):
            raise ValueError("invalid game entry")
        for family, row in rows.items():
            if family not in RUNNERS:
                continue
            _check_row(RUNNERS[family], row)
            if type(row.get("hold", False)) is not bool:
                raise ValueError("invalid hold flag")
            if type(row.get("needs_family", False)) is not bool:
                raise ValueError("invalid needs_family flag")
            if "from_version" in row and base_version(row["from_version"]) is None:
                raise ValueError("invalid from_version")
            known.setdefault(kind, {})[family] = row
    return known


def _build(family: str, row: dict) -> tuple[str, int, str]:
    """What a row's tag stands for: digest, size and archive name."""
    from .runners import RUNNERS

    return row["sha256"], row["size"], _asset(RUNNERS[family], row["tag"], row.get("file"))


def _one_build_per_tag(families: dict[str, dict], games: dict[str, dict[str, dict]]) -> None:
    """Raise when one tag names two different archives: installs are found by tag."""
    seen: dict[tuple[str, str], tuple[str, int, str]] = {}
    rows = [*families.items(), *(item for entry in games.values() for item in entry.items())]
    for family, row in rows:
        build = _build(family, row)
        if seen.setdefault((family, row["tag"]), build) != build:
            raise ValueError("one runner tag names two builds")


def _eligible(row: dict) -> bool:
    minimum = row.get("min_nadare")
    return row["tested"]["yes"] and (
        minimum is None or updatecheck.version_key(__version__) >= updatecheck.version_key(minimum)
    )


def _accepted_pins(state: dict) -> tuple[dict | None, dict[str, tuple[dict, dict]]]:
    """Verify the saved manifest and any retained per-family envelopes (#1903)."""
    from .runners import RUNNERS

    try:
        accepted_env = state.get("accepted")
        doc, _skipped, _below_floor = _verified(accepted_env)
    except Exception:  # noqa: BLE001 - any bad saved input means the built-in pin
        return None, {}
    pins: dict[str, tuple[dict, dict]] = {}
    retained = state.get("retained")
    if isinstance(retained, dict):
        for family, env in retained.items():
            if family not in RUNNERS:
                continue
            try:
                rdoc, _rskipped, _rbelow = _verified(env)
            except Exception:  # noqa: BLE001 - bad retained envelope falls back to built-in pin
                continue
            if rdoc["epoch"] > doc["epoch"]:
                continue
            rrow = rdoc["runners"].get(family)
            if rrow and _eligible(rrow):
                pins[family] = (rrow, env)
    for family, row in doc["runners"].items():
        if _eligible(row):
            pins[family] = (row, accepted_env)
    return doc, pins


def _cached_verified_state() -> tuple[dict | None, dict[str, dict]]:
    """Verify the saved state file once per content hash (#1903)."""
    global _VERIFIED_CACHE

    try:
        raw = cache_path().read_bytes()
    except OSError:
        return None, {}
    if len(raw) > _MAX_STATE_BYTES:
        return None, {}
    digest = hashlib.sha256(raw).digest()
    with _CACHE_LOCK:
        if _VERIFIED_CACHE is not None and _VERIFIED_CACHE[0] == digest:
            return _VERIFIED_CACHE[1]
    try:
        state = json.loads(raw)
    except ValueError:
        state = {}
    if not isinstance(state, dict) or not state.get("usable"):
        result: tuple[dict | None, dict[str, dict]] = (None, {})
    else:
        doc, pins = _accepted_pins(state)
        result = (doc, {family: row for family, (row, _env) in pins.items()})
    with _CACHE_LOCK:
        _VERIFIED_CACHE = (digest, result)
    return result


def effective(spec):
    """The effective RunnerSpec, without a network request or a profile write."""
    if not hosting.index_bases():
        return spec
    doc, pins = _cached_verified_state()
    if not doc:
        return spec
    row = pins.get(spec.id)
    if not row or not _eligible(row):
        return spec
    return _with_row(spec, row)


def game_entry(kind: object, family: str) -> tuple[Any, dict] | None:
    """``(RunnerSpec, row)`` of the build the signed file names for one game (#2609), if it matters.

    A plain entry is "at least this build": it counts only while it is newer than the family's
    pin. A ``hold`` entry is exactly that build, older ones included. The caller checks
    ``from_version``. Local only, like :func:`effective`.
    """
    from .runners import RUNNERS

    if not isinstance(kind, str) or family not in RUNNERS or not hosting.index_bases():
        return None
    doc, _pins = _cached_verified_state()
    row = doc["games"].get(kind, {}).get(family) if doc else None
    current = effective(RUNNERS[family])
    if not row or _game_tag(row, current.tested[0]) == current.tested[0]:
        return None
    return _with_row(RUNNERS[family], row), row


def game_rows() -> dict[str, dict[str, dict]]:
    """Every usable per-game row, ``{kind: {family: row}}`` (local only)."""
    if not hosting.index_bases():
        return {}
    doc, _pins = _cached_verified_state()
    return {
        kind: {family: row for family, row in rows.items() if _eligible(row)}
        for kind, rows in (doc["games"] if doc else {}).items()
    }


def _game_tag(row: dict | None, family_tag: str) -> str:
    """The tag a game with this entry uses when its family's pin is ``family_tag``."""
    if row and _eligible(row) and (
        row.get("hold") or version_key(row["tag"]) > version_key(family_tag)
    ):
        return row["tag"]
    return family_tag


def _with_row(spec, row: dict):
    return replace(spec, tested=(row["tag"], row["sha256"]),
                   pinned_asset=(_asset(spec, row["tag"], row.get("file")), row["size"]))


def due() -> bool:
    """Whether :func:`refresh` would use the network now."""
    if not hosting.index_bases():
        return False
    last = _read().get("attempt")
    return not isinstance(last, (int, float)) or not 0 <= time.time() - last < REFRESH_SECONDS


@dataclass
class PlayCheck:
    """A check that runs in its own thread; read ``changes`` once ``done`` is set."""

    done: threading.Event = field(default_factory=threading.Event)
    changes: list[Change] = field(default_factory=list)


def start_check(settings: Mapping[str, Any] | None) -> PlayCheck | None:
    """Start the check a launch needs first; ``None`` when nothing is due or checks are off.

    Without it the first Play after a bump still used the old runner, and someone who only
    starts games from shortcuts never got one (#2609). The caller waits :data:`PLAY_WAIT` at
    most and then plays on what is saved; a late answer counts from the next launch on.
    """
    if not (settings or {}).get("check_updates", True) or not due():
        return None
    check = PlayCheck()

    def run() -> None:
        try:
            check.changes = refresh()
        except Exception:  # noqa: BLE001 - a check must never stop a game
            log.debug("the runner check before Play failed", exc_info=True)
        finally:
            check.done.set()

    threading.Thread(target=run, name="runner-check", daemon=True).start()
    return check


def refresh() -> list[Change]:
    """Refresh at most once per six hours, including failures; return new announcements.

    Mirrors must supply a matching body/signature pair. A decode or verification
    failure on one mirror falls through to the next; it is never combined with
    a signature from another mirror.
    """
    bases = hosting.index_bases()
    if not bases:
        return []
    try:
        path = cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return _refresh_locked(bases, path)
    except OSError as exc:
        log.debug("cannot refresh runner recommendations: %s", exc)
        return []


def _refresh_locked(bases: list[str], path: Path) -> list[Change]:
    from .runners import RUNNERS

    state = _read()
    now = time.time()
    last = state.get("attempt")
    if isinstance(last, (int, float)) and 0 <= now - last < REFRESH_SECONDS:
        return []
    prior, prior_pins = _accepted_pins(state)
    state.update(attempt=now)
    # Keep the last accepted body usable through a failed check: a replayed old
    # file or an outage must not downgrade the user to the built-in floor.
    state["usable"] = prior is not None
    changes = []
    try:
        envelope = doc = skipped = below_floor = None
        last_error: Exception | None = None
        for base in bases:
            if not base.startswith("https://"):
                continue
            try:
                body = indexfetch.open_bytes(base + "runners.json")
                signature = indexfetch.open_bytes(base + "runners.json.asc", max_bytes=16384)
                candidate = {
                    "body": body.decode("utf-8"),
                    "signature": signature.decode("ascii"),
                }
                doc, skipped, below_floor = _verified(candidate)
                envelope = candidate
            except Exception as exc:  # noqa: BLE001 - fall through to the next mirror (#1903)
                last_error = exc
                continue
            break
        if doc is None:
            raise last_error or ValueError("index unavailable")
        if prior:
            if doc["epoch"] < prior["epoch"]:
                raise ValueError("replayed epoch")
            if doc["epoch"] == prior["epoch"] and envelope != state["accepted"]:
                raise ValueError("changed body at the same epoch")
        for family, row in doc["runners"].items():
            if not _eligible(row):
                continue
            spec = RUNNERS[family]
            previous = prior_pins[family][0] if family in prior_pins else None
            if previous and row["tag"] == previous["tag"] and (
                any(row[field] != previous[field] for field in ("sha256", "size"))
                or _asset(spec, row["tag"], row.get("file"))
                != _asset(spec, previous["tag"], previous.get("file"))
            ):
                raise ValueError("manifest changes an accepted build")
            previous_tag = previous["tag"] if previous else spec.tested[0]
            if version_key(row["tag"]) < version_key(previous_tag) and (
                not prior or doc["epoch"] <= prior["epoch"]
                or row.get("previous_tag") != previous_tag
            ):
                raise ValueError("rollback needs a higher epoch and the previous tag")
            if row["tag"] != previous_tag:
                changes.append(Change(family, previous_tag, row["tag"], row.get("critical", False)))
        changes += _game_changes(doc, prior, {f: row for f, (row, _env) in prior_pins.items()})
        retained = {
            family: env
            for family, (_prev_row, env) in prior_pins.items()
            if (row := doc["runners"].get(family)) is None or not _eligible(row)
        }
        if skipped and skipped != state.get("skipped"):
            log.info(
                "Ignoring runners.json entries for unknown runner families: %s",
                ", ".join(skipped),
            )
        if below_floor and below_floor != state.get("below_floor"):
            log.info(
                "Skipping runners.json entries older than the built-in pin: %s",
                ", ".join(below_floor),
            )
        state.update(
            accepted=envelope,
            retained=retained,
            usable=True,
            error=None,
            skipped=skipped,
            below_floor=below_floor,
        )
        atomicfile.write(path, json.dumps(state, ensure_ascii=False), sync_dir=True)
    except Exception as exc:  # noqa: BLE001 - keep the floor on every validation/transport failure
        reason = str(exc)
        if state.get("error") != reason:
            log.warning("Ignoring runners.json: %s", reason)
        state["error"] = reason
        state["usable"] = prior is not None
        atomicfile.write(path, json.dumps(state, ensure_ascii=False), sync_dir=True)
        return []
    for change in changes:
        if change.kind:
            log.info("Recommended runner for %s updated to %s", change.kind, change.tag)
        else:
            log.info("Recommended runner updated to %s", change.tag)
    return changes


def _game_changes(doc: dict, prior: dict | None, prior_rows: dict[str, dict]) -> list[Change]:
    """Check the per-game rows against the accepted ones and list the games whose build moves.

    Rows follow the family rules: a tag keeps its accepted build, and an entry goes back to an
    older tag only when it names the one it replaces (the epoch was checked by the caller). Leaving
    an entry out drops it: the game returns to its family's pin.
    """
    from .runners import RUNNERS

    old_games = prior["games"] if prior else {}
    accepted = [*prior_rows.items(),
                *(item for entry in old_games.values() for item in entry.items())]
    builds = {(family, row["tag"]): _build(family, row) for family, row in accepted}
    new_rows = {**prior_rows, **{f: r for f, r in doc["runners"].items() if _eligible(r)}}
    changes = []
    for family, row in new_rows.items():
        if builds.get((family, row["tag"]), _build(family, row)) != _build(family, row):
            raise ValueError("manifest changes an accepted build")
    for kind, family in sorted(
        {(k, f) for games in (old_games, doc["games"]) for k, rows in games.items() for f in rows}
    ):
        old = old_games.get(kind, {}).get(family)
        new = doc["games"].get(kind, {}).get(family)
        if new and _eligible(new):
            if builds.get((family, new["tag"]), _build(family, new)) != _build(family, new):
                raise ValueError("manifest changes an accepted build")
            if old and _eligible(old) and version_key(new["tag"]) < version_key(old["tag"]) and (
                new.get("previous_tag") != old["tag"]
            ):
                raise ValueError("a game entry's rollback needs the previous tag")
        floor = RUNNERS[family].tested[0]
        family_before = prior_rows[family]["tag"] if family in prior_rows else floor
        family_after = new_rows[family]["tag"] if family in new_rows else floor
        before, after = _game_tag(old, family_before), _game_tag(new, family_after)
        if before == after or (before, after) == (family_before, family_after):
            continue  # nothing moves, or the family's own change says it
        critical = bool(new and after == new["tag"] and new.get("critical", False))
        changes.append(Change(family, before, after, critical, kind))
    return changes


def critical_offers(change: Change, profiles: dict) -> list[str]:
    """Names to offer a critical update to; this never changes a profile or running process."""
    from . import runners

    if not change.critical:
        return []

    def concerned(profile: dict) -> bool:
        if change.kind:
            return profile.get("backend") == change.kind
        # A game with its own entry does not go to the family's new build (#2609).
        return game_entry(profile.get("backend"), change.family) is None

    return [name for name, profile in profiles.items()
            if (build := runners._named_build(profile))
            and runners.matches_tag(build, change.previous_tag)
            and concerned(profile)]
