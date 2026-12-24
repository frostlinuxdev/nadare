# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game chronological timeline engine (#2507).

Derives one game's timeline at view/export time from v2/v1/legacy flat run logs,
``background.log``, tagged ``nadare.log`` lines, discovered game logs (Unity,
Unreal, DXVK, Proton, CZN stub), ``steam-runtime-system-info.log`` and
``nadare-stacks.log``. Files remain separate on disk as storage.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import gamelogs, logfmt, logview, paths, report, runlog, steamrt
from . import logging as nadare_logging

#: Default size cap for rendered ``timeline.txt`` (2 MiB, #2507 / #2509).
TIMELINE_MAX_BYTES = 2 * 1024 * 1024

#: Time window around a launch run for attaching external game logs by mtime.
ATTACH_BEFORE_S = 2.0
ATTACH_AFTER_S = 30.0

_HEADER_RE = re.compile(
    r"^=+\s+(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"\s+(?P<op>\S+)\s+\((?P<label>[^)]+)\)\s+\|\s+nadare\s+(?P<ver>.+?)\s+=+$"
)
_KV_HEADER_RE = re.compile(r"^(?P<key>run_id|started|pid|build):\s*(?P<val>.+?)\s*$")
_OFFSET_RE = re.compile(r"^\+\s*(?P<sec>\d+(?:\.\d+)?)s\s+(?P<body>.*)$")
_KIND_RE = re.compile(r"^\[(?P<kind>[a-z0-9_./-]+)\]\s*(?P<msg>.*)$")
_APP_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"\s+(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(?P<logger>[^:]+):\s*(?P<msg>.*)$"
)
_TAG_RUN_RE = re.compile(
    r"^\[(?P<gid>[^/\]]+)/(?P<op>[^#\]]+)#(?P<rid>[0-9a-f]{6})\]\s*(?P<rest>.*)$"
)
_TAG_GAME_RE = re.compile(r"^\[(?P<gid>[^/\]]+)\]\s*(?P<rest>.*)$")
_PATCH_SKIP_RE = re.compile(r"^(?:object\s+)?patch\s+\S+\s+skipped:\s*(?P<reason>.+)$", re.I)
_HEX_OR_NUM_RE = re.compile(r"\b(?:0x[0-9a-f]+|\d+(?:\.\d+)?)\b", re.I)
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z]:\\|/)[^\s,;]+")

_WINE_NOISE_RE = re.compile(
    r"^(?:info:\s+|fixme:|trace:|DXVK:\s+info|vkd3d:info|"
    r"\d+\.\d+:\w+:\w+:fixme:|\d+\.\d+:\w+:\w+:trace:)",
    re.I,
)
_WINE_ERR_RE = re.compile(
    r"^(?:err:|error:|fatal:|unhandled\s+page\s+fault|wine:\s*unhandled|"
    r"\d+\.\d+:\w+:\w+:err:)",
    re.I,
)
_WINE_WARN_RE = re.compile(r"^(?:warn:|warning:|\d+\.\d+:\w+:\w+:warn:)", re.I)
_CRASH_RE = re.compile(
    r"unhandled\s+(?:page\s+fault|exception)|traceback\s+\(most\s+recent\s+call\s+last\)|"
    r"signal=SIG(?:SEGV|ABRT|ILL|BUS|FPE)",
    re.I,
)
_RAW_LAUNCH_DETAIL_RE = re.compile(r"^(?:env|exec|runner|gpu\s+available|renderer):", re.I)

_LEVEL_RANK = {"debug": 10, "info": 20, "warn": 30, "error": 40}


@dataclass(frozen=True)
class TimelineEvent:
    """One chronological event in a game's unified timeline (#2507)."""

    ts: datetime
    dt_ms: int | None
    seq: int
    game: str
    run_id: str | None
    op: str
    source: str  # nadare | nadare.<mod> | wine | dxvk | vkd3d | game:<rel> | system
    level: str  # debug | info | warn | error
    kind: str  # run_start | step | status | progress | log | attachment | run_end
    msg: str
    raw: str = ""
    repeat: int = 1
    attachment: Path | None = None
    attachment_size: int = 0
    template: str = ""
    is_wine_noise: bool = False

    def shared_label(self, text: str) -> str:
        text = report.redact_for_share(text)
        return gamelogs.mask_name(text) if self.kind == "attachment" else text

    def to_dict(self, *, redact: bool = False) -> dict[str, Any]:
        """Serialize to a JSON-friendly dictionary (used by ``nadare logs --json``)."""
        msg = self.shared_label(self.msg) if redact else self.msg
        data: dict[str, Any] = {
            "ts": self.ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "dt_ms": self.dt_ms,
            "seq": self.seq,
            "game": report.shared_game(self.game) if redact else self.game,
            "run_id": self.run_id,
            "op": self.op,
            "source": self.shared_label(self.source) if redact else self.source,
            "level": self.level,
            "kind": self.kind,
            "msg": msg,
            "repeat": self.repeat,
        }
        if self.attachment is not None:
            att = str(self.attachment)
            data["attachment"] = self.shared_label(att) if redact else att
            data["attachment_size"] = self.attachment_size
        return data


@dataclass(frozen=True)
class EventGroup:
    """Consecutive similar non-error events folded at view/export time (#2507)."""

    group_id: str
    ts: datetime
    source: str
    level: str
    summary: str
    events: tuple[TimelineEvent, ...]


@dataclass(frozen=True)
class TimelineRun:
    """One operation run (v2, v1, legacy session, or background probe) in a timeline (#2507)."""

    profile: str | None
    game_id: str
    op: str
    run_id: str | None
    path: Path | None
    status: str  # running | ok | failed | cancelled | interrupted
    started: datetime
    ended: datetime | None
    duration_secs: float | None
    build: str
    pid: int | None
    note: str
    failure_reason: str
    error_count: int
    events: tuple[TimelineEvent, ...]
    attachments: tuple[TimelineEvent, ...] = ()
    size: int = 0


@dataclass(frozen=True)
class GameTimeline:
    """Complete derived timeline for one game (or all games/app)."""

    profile: str | None
    runs: tuple[TimelineRun, ...]
    orphan_events: tuple[TimelineEvent, ...] = ()

    def all_events(self) -> list[TimelineEvent]:
        """Return every event across runs, attachments, and orphans in chronological order."""
        items: list[TimelineEvent] = []
        for run in self.runs:
            items.extend(run.events)
            items.extend(run.attachments)
        items.extend(self.orphan_events)
        items.sort(key=lambda e: (e.ts, e.run_id or "", e.seq))
        return items


def parse_utc(text: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into a UTC-aware :class:`datetime`.

    Naive legacy timestamps (pre-#2504) are interpreted as local wall clock and
    converted to UTC so they align with modern UTC logs.
    """
    raw = text.strip().replace(" ", "T")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.astimezone().astimezone(UTC)
    return dt.astimezone(UTC)


def normalize_template(source: str, kind: str, msg: str) -> str:
    """Compute a grouping template for repeat collapsing."""
    if kind == "progress":
        return "progress"
    m_patch = _PATCH_SKIP_RE.match(msg)
    if m_patch:
        return f"patch_skip:{m_patch['reason'].strip().lower()}"
    if source in {"dxvk", "vkd3d", "wine"} and _WINE_NOISE_RE.match(msg):
        return "wine_noise"
    norm = _PATH_TOKEN_RE.sub("<path>", msg)
    norm = _HEX_OR_NUM_RE.sub("<n>", norm)
    return f"{source}:{kind}:{norm.strip().lower()}"


#: Operations that never start Wine: their untagged ``[log]`` lines are the backend's own (#2507).
_NO_WINE_OPS = frozenset(
    {
        "install",
        "update",
        "predownload",
        "verify",
        "remove",
        "remove_qualities",
        "status",
        "background",
        "login",
        "move",
        "fetch_art",
        "patch",
    }
)


def _classify_line(body: str, op: str = "") -> tuple[str, str, str, str, bool]:
    """Return ``(source, level, kind, msg, is_wine_noise)`` for a run log body line."""
    m_kind = _KIND_RE.match(body)
    if m_kind:
        raw_kind = m_kind["kind"].lower()
        msg = m_kind["msg"].strip()
        if raw_kind == "step":
            return "nadare", "info", "step", msg, False
        if raw_kind == "status":
            return "nadare", "info", "status", msg, False
        if raw_kind == "done":
            return "nadare", "info", "status", msg, False
        if raw_kind == "progress":
            return "nadare", "info", "progress", msg, False
        if raw_kind == "end":
            st, _note, _dur = logfmt._parse_end_line(msg)  # noqa: SLF001
            lvl = "error" if st == "failed" else "info"
            return "nadare", lvl, "run_end", msg, False
        if raw_kind == "error":
            return "nadare", "error", "log", msg, False
        if raw_kind == "warn":
            return "nadare", "warn", "log", msg, False
        if "/" in raw_kind:
            lvl_part, mod = raw_kind.split("/", 1)
            lvl = {"error": "error", "warn": "warn", "info": "info", "debug": "debug"}.get(
                lvl_part, "info"
            )
            return f"nadare.{mod}", lvl, "log", msg, False
        # [log] or other game/runner output
        return _classify_untagged(msg, op)
    return _classify_untagged(body, op)


def _classify_untagged(msg: str, op: str = "") -> tuple[str, str, str, str, bool]:
    low = msg.lower()
    src = "wine"
    if op.lower() in _NO_WINE_OPS:
        src = "nadare"
    elif "dxvk" in low:
        src = "dxvk"
    elif "vkd3d" in low:
        src = "vkd3d"
    elif _RAW_LAUNCH_DETAIL_RE.match(msg):
        src = "nadare"

    if _WINE_ERR_RE.match(msg) or _CRASH_RE.search(msg):
        clean = re.sub(r"^error:\s*", "", msg, flags=re.I).strip()
        return src, "error", "log", clean or msg, False
    if _WINE_WARN_RE.match(msg):
        return src, "warn", "log", msg, False
    if _WINE_NOISE_RE.match(msg):
        return src, "info", "log", msg, True
    if src == "nadare":
        return "nadare", "info", "log", msg, False
    return "wine", "info", "log", msg, False


def _parse_session_to_run(
    session_text: str,
    *,
    path: Path,
    profile: str | None,
    game_id: str,
    fallback_op: str,
    mtime_utc: datetime,
    size: int,
    is_last_session: bool,
    is_locked: bool | None,
) -> TimelineRun:
    op = fallback_op
    run_id: str | None = None
    started_utc: datetime | None = None
    first_line_ts: str | None = None
    pid: int | None = None
    build = ""

    events: list[TimelineEvent] = []
    seq = 0
    last_dt_ms: int | None = None
    end_info: tuple[str, str, float | None] | None = None
    last_error = ""
    last_progress = ""
    last_step = ""
    errors = 0

    lines = session_text.splitlines()
    body_start = 0
    # Parse header + optional v2 metadata lines.
    for idx, raw_line in enumerate(lines[:10]):
        stripped = raw_line.strip()
        if not stripped:
            body_start = idx + 1
            continue
        m_hdr = _HEADER_RE.match(stripped)
        if m_hdr:
            first_line_ts = m_hdr["ts"]
            if fallback_op != "background":
                op = m_hdr["op"].lower()
            body_start = idx + 1
            continue
        m_kv = _KV_HEADER_RE.match(stripped)
        if m_kv:
            k, v = m_kv["key"], m_kv["val"]
            if k == "run_id":
                run_id = v
            elif k == "started":
                started_utc = parse_utc(v)
            elif k == "pid" and v.isdigit():
                pid = int(v)
            elif k == "build":
                build = v
            body_start = idx + 1
            continue
        break

    if started_utc is None:
        if first_line_ts is not None:
            # v2 files always write `started: ...Z`, so a naive first line without `started:` is v1.
            started_utc = parse_utc(first_line_ts) or mtime_utc
        else:
            started_utc = mtime_utc

    for raw_line in lines[body_start:]:
        stripped = raw_line.strip()
        if not stripped:
            continue
        m_off = _OFFSET_RE.match(stripped)
        if m_off:
            offset_s = float(m_off["sec"])
            dt_ms: int | None = round(offset_s * 1000)
            last_dt_ms = dt_ms
            ts = started_utc + timedelta(milliseconds=dt_ms)
            body = m_off["body"].strip()
        else:
            dt_ms = last_dt_ms
            ts = started_utc + timedelta(milliseconds=dt_ms) if dt_ms is not None else started_utc
            body = stripped

        src, level, kind, msg, wine_noise = _classify_line(body, op)
        if kind == "run_end":
            end_info = logfmt._parse_end_line(msg)  # noqa: SLF001
            if end_info[0] == "failed":
                level = "error"
        elif level == "error":
            errors += 1
            last_error = msg
        elif kind == "progress":
            last_progress = msg
        elif kind == "step":
            last_step = msg

        events.append(
            TimelineEvent(
                ts=ts,
                dt_ms=dt_ms,
                seq=seq,
                game=profile or game_id,
                run_id=run_id,
                op=op,
                source=src,
                level=level,
                kind=kind,
                msg=msg,
                raw=raw_line,
                template=normalize_template(src, kind, msg),
                is_wine_noise=wine_noise,
            )
        )
        seq += 1

    if end_info is not None:
        status, note, dur = end_info
        if dur is None and last_dt_ms is not None:
            dur = last_dt_ms / 1000.0
        if status == "failed" and last_error and note in {"Failed", ""}:
            note = last_error
        failure_reason = note if status == "failed" else ""
        if status == "failed" and errors == 0:
            errors = 1
        ended = started_utc + timedelta(seconds=dur) if dur is not None else mtime_utc
    elif is_last_session and is_locked is True:
        status = "running"
        dur = max(0.0, (datetime.now(UTC) - started_utc).total_seconds())
        note = last_progress or last_step or "In progress"
        failure_reason = ""
        ended = None
    elif (
        is_last_session
        and is_locked is None
        and (datetime.now(UTC) - mtime_utc).total_seconds() <= 120.0
    ):
        status = "running"
        dur = max(0.0, (datetime.now(UTC) - started_utc).total_seconds())
        note = last_progress or last_step or "In progress"
        failure_reason = ""
        ended = None
    else:
        status = "interrupted"
        dur = (
            (last_dt_ms / 1000.0)
            if last_dt_ms is not None
            else max(0.0, (mtime_utc - started_utc).total_seconds())
        )
        note = last_error or "Ended unexpectedly"
        failure_reason = last_error
        ended = mtime_utc

    return TimelineRun(
        profile=profile,
        game_id=game_id,
        op=op,
        run_id=run_id,
        path=path,
        status=status,
        started=started_utc,
        ended=ended,
        duration_secs=dur,
        build=build,
        pid=pid,
        note=note,
        failure_reason=failure_reason,
        error_count=errors,
        events=tuple(events),
        size=size,
    )


def parse_run_file(
    path: Path | str,
    *,
    profile: str | None = None,
    operation: str | None = None,
    text: str | None = None,
    head_bytes: int = 64 * 1024,
    tail_bytes: int = 512 * 1024,
) -> list[TimelineRun]:
    """Parse one run log file (v2, v1, legacy flat multi-session, or background.log) (#2507)."""
    target = Path(path)
    try:
        st = target.stat()
        mtime_utc = datetime.fromtimestamp(st.st_mtime, tz=UTC)
        size = st.st_size
    except OSError:
        return []
    body = text if text is not None else logview.read_head_and_tail(target, head_bytes, tail_bytes)
    if not body.strip():
        return []

    op = operation or runlog.operation_of(target) or "run"
    gid = runlog.game_id(profile) if profile else target.parent.name
    is_locked = None if op in {"background", "app"} else runlog.is_run_locked(target)

    parts = [p for p in logview.sessions(body) if p.strip()]
    if not parts:
        return []
    runs: list[TimelineRun] = []
    for idx, part in enumerate(parts):
        runs.append(
            _parse_session_to_run(
                part,
                path=target,
                profile=profile,
                game_id=gid,
                fallback_op=op,
                mtime_utc=mtime_utc,
                size=size,
                is_last_session=(idx == len(parts) - 1),
                is_locked=is_locked,
            )
        )
    return runs


def parse_app_log(
    logs_dir: Path | str,
    *,
    profile: str | None = None,
    run_ids: Iterable[str] = (),
    max_bytes: int = 2 * 1024 * 1024,
) -> list[TimelineEvent]:
    """Read ``nadare.log`` (+ ``.1`` when small) and extract attributed lines (#2507)."""
    root = Path(logs_dir)
    known_rids = set(run_ids)
    wanted_gid = runlog.game_id(profile) if profile else None

    main_path = root / nadare_logging.DEFAULT_FILE
    chunks: list[str] = []
    try:
        if main_path.is_file():
            if main_path.stat().st_size < 32 * 1024:
                prev = root / f"{nadare_logging.DEFAULT_FILE}.1"
                if prev.is_file():
                    chunks.append(logview.read_tail(prev, max_bytes=256 * 1024))
            chunks.append(logview.read_tail(main_path, max_bytes=max_bytes))
    except OSError:
        return []

    events: list[TimelineEvent] = []
    seq = 0
    try:
        file_mtime = datetime.fromtimestamp(main_path.stat().st_mtime, tz=UTC)
    except OSError:
        file_mtime = datetime.now(UTC)
    last_ts = file_mtime
    last_gid: str | None = None
    last_op = "app"
    last_rid: str | None = None
    last_src = "nadare"

    for text in chunks:
        for raw_line in text.splitlines():
            if not raw_line.strip():
                continue
            m = _APP_LINE_RE.match(raw_line)
            if not m:
                if wanted_gid is not None and last_gid != wanted_gid:
                    continue
                if last_rid is not None and last_rid in known_rids:
                    continue
                lvl = "error" if _WINE_ERR_RE.match(raw_line.strip()) else "info"
                events.append(
                    TimelineEvent(
                        ts=last_ts,
                        dt_ms=None,
                        seq=seq,
                        game=profile or (last_gid or ""),
                        run_id=last_rid,
                        op=last_op,
                        source=last_src,
                        level=lvl,
                        kind="log",
                        msg=raw_line.strip(),
                        raw=raw_line,
                        template=normalize_template(last_src, "log", raw_line.strip()),
                    )
                )
                seq += 1
                continue
            ts = parse_utc(m["ts"])
            if ts is None:
                continue
            last_ts = ts
            level_raw = m["level"].upper()
            level = {
                "DEBUG": "debug",
                "INFO": "info",
                "WARNING": "warn",
                "ERROR": "error",
                "CRITICAL": "error",
            }.get(level_raw, "info")
            short_mod = m["logger"].strip().rsplit(".", 1)[-1] or "nadare"
            source = f"nadare.{short_mod}" if short_mod != "nadare" else "nadare"
            last_src = source
            msg = m["msg"].strip()
            line_gid: str | None = None
            line_op = "app"
            line_rid: str | None = None

            m_run = _TAG_RUN_RE.match(msg)
            if m_run:
                line_gid = m_run["gid"]
                line_op = m_run["op"]
                line_rid = m_run["rid"]
                msg = m_run["rest"].strip()
            else:
                m_game = _TAG_GAME_RE.match(msg)
                if m_game:
                    line_gid = m_game["gid"]
                    msg = m_game["rest"].strip()
            last_gid, last_op, last_rid = line_gid, line_op, line_rid
            if line_rid is not None and line_rid in known_rids:
                continue  # already mirrored into that run's file: no double-display

            if wanted_gid is not None:
                if line_gid != wanted_gid:
                    continue
            events.append(
                TimelineEvent(
                    ts=ts,
                    dt_ms=None,
                    seq=seq,
                    game=profile or (line_gid or ""),
                    run_id=line_rid,
                    op=line_op,
                    source=source,
                    level=level,
                    kind="log",
                    msg=msg,
                    raw=raw_line,
                    template=normalize_template(source, "log", msg),
                )
            )
            seq += 1
    return events


def discover_attachments(
    logs_dir: Path | str,
    *,
    profile: str | None = None,
    game_folders: Mapping[str, tuple[Path | None, Path | None]] | None = None,
    include_system: bool = True,
) -> list[TimelineEvent]:
    """Discover game logs, CZN stub log, steam-runtime and stack dumps as blocks (#2507)."""
    root = Path(logs_dir)
    out: list[TimelineEvent] = []
    seq = 0
    seen_paths: set[Path] = set()

    for owner, (install, prefix) in sorted((game_folders or {}).items()):
        if profile is not None and owner != profile:
            continue
        for item in gamelogs.find(install, prefix):
            try:
                st = item.path.stat()
            except OSError:
                continue
            seen_paths.add(item.path)
            ts = datetime.fromtimestamp(st.st_mtime, tz=UTC)
            out.append(
                TimelineEvent(
                    ts=ts,
                    dt_ms=None,
                    seq=seq,
                    game=owner,
                    run_id=None,
                    op="launch",
                    source=f"game:{item.name}",
                    level="info",
                    kind="attachment",
                    msg=f"{item.name} ({_fmt_size(st.st_size)})",
                    raw=str(item.path),
                    attachment=item.path,
                    attachment_size=st.st_size,
                )
            )
            seq += 1

        # CZN stub log in logs_dir or prefix (symlink-safe).
        stub_candidates = [root / f"{owner}-czn-stub.log"]
        if prefix is not None:
            stub_candidates.append(Path(prefix) / f"{owner}-czn-stub.log")
        for cand in stub_candidates:
            if cand in seen_paths:
                continue
            try:
                if cand.is_symlink() or not cand.is_file():
                    continue
                st = cand.stat()
            except OSError:
                continue
            seen_paths.add(cand)
            out.append(
                TimelineEvent(
                    ts=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                    dt_ms=None,
                    seq=seq,
                    game=owner,
                    run_id=None,
                    op="launch",
                    source=f"game:{cand.name}",
                    level="info",
                    kind="attachment",
                    msg=f"{cand.name} ({_fmt_size(st.st_size)})",
                    raw=str(cand),
                    attachment=cand,
                    attachment_size=st.st_size,
                )
            )
            seq += 1

    # Also check logs/<profile>-czn-stub.log even when game_folders wasn't passed.
    if profile:
        cand = root / f"{profile}-czn-stub.log"
        if cand not in seen_paths and not cand.is_symlink() and cand.is_file():
            try:
                st = cand.stat()
                seen_paths.add(cand)
                out.append(
                    TimelineEvent(
                        ts=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                        dt_ms=None,
                        seq=seq,
                        game=profile,
                        run_id=None,
                        op="launch",
                        source=f"game:{cand.name}",
                        level="info",
                        kind="attachment",
                        msg=f"{cand.name} ({_fmt_size(st.st_size)})",
                        raw=str(cand),
                        attachment=cand,
                        attachment_size=st.st_size,
                    )
                )
                seq += 1
            except OSError:
                pass

    if include_system:
        for sys_name in (steamrt.LOG_NAME, nadare_logging.STACKS_FILE):
            sys_path = root / sys_name
            try:
                if sys_path.is_symlink() or not sys_path.is_file():
                    continue
                st = sys_path.stat()
            except OSError:
                continue
            out.append(
                TimelineEvent(
                    ts=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                    dt_ms=None,
                    seq=seq,
                    game=profile or "",
                    run_id=None,
                    op="app",
                    source="system",
                    level="info",
                    kind="attachment",
                    msg=f"{sys_name} ({_fmt_size(st.st_size)})",
                    raw=str(sys_path),
                    attachment=sys_path,
                    attachment_size=st.st_size,
                )
            )
            seq += 1

    return out


def attach_blocks(
    runs: list[TimelineRun],
    attachments: list[TimelineEvent],
    *,
    now: datetime | None = None,
) -> tuple[list[TimelineRun], list[TimelineEvent]]:
    """Anchor game/CZN attachments to the launch run whose time window matches (#2507)."""
    ref_now = now or datetime.now(UTC)
    by_run: dict[int, list[TimelineEvent]] = {i: list(r.attachments) for i, r in enumerate(runs)}
    orphans: list[TimelineEvent] = []

    for att in attachments:
        if not att.source.startswith("game:"):
            orphans.append(att)
            continue
        best_idx: int | None = None
        best_dist: float | None = None
        for idx, run in enumerate(runs):
            if run.op != "launch":
                continue
            if att.game and run.profile and att.game != run.profile:
                continue
            lo = run.started - timedelta(seconds=ATTACH_BEFORE_S)
            hi = (run.ended or ref_now) + timedelta(seconds=ATTACH_AFTER_S)
            if lo <= att.ts <= hi:
                dist = abs((att.ts - (run.ended or run.started)).total_seconds())
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    best_idx = idx
        if best_idx is not None:
            by_run[best_idx].append(replace(att, run_id=runs[best_idx].run_id))
        else:
            orphans.append(att)

    updated = [
        replace(run, attachments=tuple(sorted(by_run[idx], key=lambda e: e.ts)))
        for idx, run in enumerate(runs)
    ]
    return updated, orphans


def collapse_events(events: Iterable[TimelineEvent]) -> list[TimelineEvent | EventGroup]:
    """Fold consecutive repeats (skips, progress ticks, Wine/DXVK info); never errors/crashes."""
    seq = list(events)
    out: list[TimelineEvent | EventGroup] = []
    idx = 0
    while idx < len(seq):
        ev = seq[idx]
        if (
            ev.level == "error"
            or ev.kind in {"step", "run_end", "attachment"}
            or _CRASH_RE.search(ev.msg)
        ):
            out.append(ev)
            idx += 1
            continue

        end = idx + 1
        while end < len(seq):
            nxt = seq[end]
            if (
                nxt.level == "error"
                or nxt.kind in {"step", "run_end", "attachment"}
                or _CRASH_RE.search(nxt.msg)
            ):
                break
            if ev.is_wine_noise and nxt.is_wine_noise:
                end += 1
                continue
            if ev.kind == "progress" and nxt.kind == "progress":
                end += 1
                continue
            if nxt.source == ev.source and nxt.template == ev.template:
                end += 1
                continue
            break

        run = seq[idx:end]
        min_fold = (
            2
            if (ev.kind == "progress" or ev.is_wine_noise or ev.template.startswith("patch_skip:"))
            else 3
        )
        if len(run) >= min_fold:
            summary = _summarize_group(run)
            gid = hashlib.sha1(
                f"{idx}:{run[0].ts.isoformat()}:{run[0].template}:{len(run)}".encode()
            ).hexdigest()[:10]
            out.append(
                EventGroup(
                    group_id=gid,
                    ts=run[0].ts,
                    source=run[0].source,
                    level=run[0].level,
                    summary=summary,
                    events=tuple(run),
                )
            )
        else:
            out.extend(run)
        idx = end
    return out


def _summarize_group(run: list[TimelineEvent]) -> str:
    first = run[0]
    count = len(run)
    if first.kind == "progress":
        latest = re.sub(r"^download:\s*", "", run[-1].msg, flags=re.I).strip()
        return f"Download: {latest} ({count} updates)" if latest else f"Progress ({count} updates)"
    if first.is_wine_noise:
        return f"DXVK/Wine info ({count} lines)"
    m_patch = _PATCH_SKIP_RE.match(first.msg)
    if m_patch:
        return f"{count} patches skipped: {m_patch['reason'].strip()}"
    sample = first.msg[:87].rstrip() + "…" if len(first.msg) > 90 else first.msg
    return f"{sample} ({count} lines)"


def source_bucket(event: TimelineEvent) -> str:
    """Map an event's source/op to one filter bucket: nadare | wine | game | bg | system."""
    if event.op == "background":
        return "bg"
    if event.source == "system":
        return "system"
    if event.source.startswith("game:"):
        return "game"
    if event.source in {"wine", "dxvk", "vkd3d"}:
        return "wine"
    return "nadare"


def filter_timeline_events(
    events: Iterable[TimelineEvent],
    *,
    mode: str = "detailed",
    levels: set[str] | None = None,
    min_level: str | None = None,
    sources: set[str] | None = None,
    query: str = "",
    since: datetime | None = None,
    hide_wine_noise: bool = False,
) -> list[TimelineEvent]:
    """Filter timeline events by Summary/Detailed preset, levels, sources, search, and time."""
    needle = query.lower().strip()
    min_rank = _LEVEL_RANK.get(min_level.lower(), 0) if min_level else 0
    out: list[TimelineEvent] = []
    for ev in events:
        if since is not None and ev.ts < since:
            continue
        if mode == "summary":
            if ev.level == "debug" or ev.kind == "progress":
                continue
            if ev.is_wine_noise:
                continue
            if ev.kind == "log" and ev.level == "info" and _RAW_LAUNCH_DETAIL_RE.match(ev.msg):
                continue
        if hide_wine_noise and ev.is_wine_noise:
            continue
        if levels is not None and ev.level not in levels:
            continue
        if min_rank and _LEVEL_RANK.get(ev.level, 0) < min_rank:
            continue
        if sources is not None and source_bucket(ev) not in sources:
            continue
        if needle and needle not in ev.msg.lower() and needle not in ev.raw.lower():
            continue
        out.append(ev)
    return out


def _parse_run_file_cached(
    path: Path,
    profile: str | None,
    operation: str | None,
    cache: dict[str, tuple[tuple[int, int, int], list[TimelineRun]]] | None,
) -> list[TimelineRun]:
    if cache is None:
        return parse_run_file(path, profile=profile, operation=operation)
    key = f"{path}\0{profile or ''}\0{operation or ''}"
    try:
        st = path.stat()
    except OSError:
        cache.pop(key, None)
        return parse_run_file(path, profile=profile, operation=operation)
    sig = (st.st_size, st.st_mtime_ns, st.st_ino)
    hit = cache.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    parsed = parse_run_file(path, profile=profile, operation=operation)
    if any(r.status == "running" for r in parsed):
        cache.pop(key, None)
    else:
        cache[key] = (sig, parsed)
    return parsed


def build_timeline(
    profiles: Iterable[str],
    directory: Path | str | None = None,
    *,
    profile: str | None = None,
    game_folders: Mapping[str, tuple[Path | None, Path | None]] | None = None,
    include_app_log: bool = True,
    include_system: bool = True,
    now: datetime | None = None,
    cache: dict[str, tuple[tuple[int, int, int], list[TimelineRun]]] | None = None,
) -> GameTimeline:
    """Build a :class:`GameTimeline` for ``profile`` (or all games/app when ``None``) (#2507).

    ``cache`` keeps each file's parsed runs between calls, so a refresh re-reads only the
    files that changed (#2571). A file with a running run is always read again: whether it
    still runs depends on its lock and the clock, not on the file.
    """
    root = Path(directory) if directory is not None else paths.logs_dir()
    log_files = logview.list_logs(profiles, root, profile=profile)

    runs: list[TimelineRun] = []
    for lf in log_files:
        if lf.operation == "app":
            continue
        runs.extend(_parse_run_file_cached(lf.path, lf.profile, lf.operation, cache))

    runs.sort(key=lambda r: (r.started, r.run_id or ""), reverse=True)
    run_ids = {r.run_id for r in runs if r.run_id}

    attachments = discover_attachments(
        root, profile=profile, game_folders=game_folders, include_system=include_system
    )
    runs, orphan_attachments = attach_blocks(runs, attachments, now=now)

    orphans: list[TimelineEvent] = list(orphan_attachments)
    if include_app_log:
        orphans.extend(parse_app_log(root, profile=profile, run_ids=run_ids))
    orphans.sort(key=lambda e: (e.ts, e.seq))

    return GameTimeline(profile=profile, runs=tuple(runs), orphan_events=tuple(orphans))


def render_timeline_text(
    tl: GameTimeline,
    *,
    redact: bool = True,
    detailed: bool = True,
    include_game_logs: bool = False,
    max_bytes: int = TIMELINE_MAX_BYTES,
    local_time: bool = True,
) -> str:
    """Render a :class:`GameTimeline` to human-readable ``timeline.txt`` (#2507, #2509)."""
    mode = "detailed" if detailed else "summary"
    title = tl.profile or "All games"
    header = f"# Nadare timeline ({title})\n\n"
    sections: list[str] = []

    def _fmt_ts(dt: datetime) -> str:
        shown = dt.astimezone() if local_time else dt.astimezone(UTC)
        return shown.strftime("%Y-%m-%d %H:%M:%S")

    def _fmt_hms(dt: datetime) -> str:
        shown = dt.astimezone() if local_time else dt.astimezone(UTC)
        return shown.strftime("%H:%M:%S")

    for run in tl.runs:
        lines: list[str] = []
        dur = logfmt.format_duration(run.duration_secs, running=(run.status == "running"))
        meta = [run.status.upper(), logfmt.operation_label(run.op), _fmt_ts(run.started)]
        if dur:
            meta.append(dur)
        if run.run_id:
            meta.append(f"#{run.run_id}")
        if run.build:
            meta.append(run.build)
        lines.append("== " + " · ".join(meta) + " ==")

        filtered = filter_timeline_events(run.events, mode=mode)
        for item in collapse_events(filtered):
            if isinstance(item, EventGroup):
                lines.append(f"  {_fmt_hms(item.ts)}  {item.source:<14}  > {item.summary}")
            else:
                lines.append(f"  {_fmt_hms(item.ts)}  {item.source:<14}  [{item.level}] {item.msg}")

        for att in run.attachments:
            source, msg = att.source, att.msg
            if redact:
                # A game log's file name can hold the account id (#2157).
                source, msg = gamelogs.mask_name(source), gamelogs.mask_name(msg)
            lines.append(f"  {_fmt_hms(att.ts)}  {source:<14}  [attachment] {msg}")
            if include_game_logs and att.attachment is not None:
                excerpt = logview.read_head_and_tail(
                    att.attachment, head_bytes=4096, tail_bytes=16384
                )
                if redact:
                    # Same masking as the Logs window and the log bundle (#2507).
                    excerpt = report.redact_for_share(excerpt, game_log=True)
                for ex_line in excerpt.splitlines()[:200]:
                    lines.append(f"      {ex_line}")

        if run.status == "running":
            lines.append("--- [state: STILL RUNNING] ---")
        elif run.status == "interrupted":
            lines.append(
                "--- [state: INTERRUPTED (no [end] line; process exited or was killed)] ---"
            )
        sections.append("\n".join(lines) + "\n")

    if tl.orphan_events:
        orphan_lines = ["== Other events & attachments =="]
        for ev in filter_timeline_events(tl.orphan_events, mode=mode):
            source, msg = ev.source, ev.msg
            if redact and ev.kind == "attachment":
                source, msg = ev.shared_label(source), ev.shared_label(msg)
            orphan_lines.append(f"  {_fmt_ts(ev.ts)}  {source:<14}  [{ev.level}] {msg}")
        if len(orphan_lines) > 1:
            sections.append("\n".join(orphan_lines) + "\n")

    # Fit within max_bytes, keeping newest runs whole first.
    kept: list[str] = []
    budget = max(0, max_bytes - len(header.encode("utf-8")))
    used = 0
    for sec in sections:
        sec_text = report.redact_for_share(sec) if redact else sec
        size = len(sec_text.encode("utf-8", errors="replace")) + 1
        if kept and used + size > budget:
            kept.append("(older runs omitted to fit size limit)\n")
            break
        kept.append(sec_text)
        used += size

    head = report.redact_for_share(header) if redact else header
    return head + "\n".join(kept)


def _fmt_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


__all__ = [
    "ATTACH_AFTER_S",
    "ATTACH_BEFORE_S",
    "TIMELINE_MAX_BYTES",
    "EventGroup",
    "GameTimeline",
    "TimelineEvent",
    "TimelineRun",
    "attach_blocks",
    "build_timeline",
    "collapse_events",
    "discover_attachments",
    "filter_timeline_events",
    "normalize_template",
    "parse_app_log",
    "parse_run_file",
    "parse_utc",
    "render_timeline_text",
    "source_bucket",
]
