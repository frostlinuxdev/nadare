# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Pure formatting, summarising, filtering and collapsing for the Logs dialog (#2516).

Keeps log parsing, status classification, clock-time formatting, repeat collapsing
and HTML rendering in :mod:`nadare.core` so the GUI stays thin and every rule is
directly unit-tested without Qt.
"""

from __future__ import annotations

import hashlib
import html as _html
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import logview

#: Maximum age (seconds) for an unended run to be treated as live when no lock probe is given.
RUNNING_MTIME_WINDOW_S = 120.0

#: Tolerance (seconds) around a run's start/end when merging ``nadare.log`` lines by time window.
APP_LOG_WINDOW_PAD_S = 5.0

_HEADER_RE = re.compile(
    r"^=+\s+(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"\s+(?P<op>\S+)\s+\((?P<profile>[^)]+)\)\s+\|\s+nadare\s+(?P<ver>.+?)\s+=+$"
)
_STARTED_FIELD_RE = re.compile(
    r"^started:\s*(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s*$"
)
_OFFSET_RE = re.compile(r"^\+\s*(?P<sec>\d+(?:\.\d+)?)s\s+(?P<body>.*)$")
_KIND_RE = re.compile(r"^\[(?P<kind>[a-z0-9_./-]+)\]\s*(?P<msg>.*)$")
_APP_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"\s+(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(?P<logger>[^:]+):\s*(?P<msg>.*)$"
)
_END_AFTER_RE = re.compile(r"\bafter\s+(?P<dur>(?:\d+h)?(?:\d+m)?\d+s)\b")
_END_DUR_KV_RE = re.compile(r"\bduration=(?P<dur>(?:\d+h)?(?:\d+m)?\d+s)\b")
_END_EXIT_RE = re.compile(r"\bexit=(?P<code>-?\d+)\b")
_END_SIGNAL_RE = re.compile(r"\bsignal=(?P<sig>[A-Z0-9_]+)\b")
_END_OUTCOME_RE = re.compile(r"\boutcome=(?P<outcome>[a-z]+)\b")
_END_REASON_KV_RE = re.compile(r"\breason=(?P<reason>.+)$")
_DUR_PART_RE = re.compile(r"(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?P<s>\d+)s")
_PATCH_SKIP_RE = re.compile(r"^(?:object\s+)?patch\s+\S+\s+skipped:\s*(?P<reason>.+)$", re.I)

#: Wine/DXVK/VKD3D routine noise patterns (never matches err:/warn:/crash lines).
_WINE_NOISE_RE = re.compile(
    r"^(?:info:\s+|fixme:|trace:|warn:\s*vulkan:.*|DXVK:\s+info|vkd3d:info|"
    r"\d+\.\d+:\w+:\w+:fixme:|\d+\.\d+:\w+:\w+:trace:)",
    re.I,
)
_WINE_ERR_RE = re.compile(
    r"^(?:err:|error:|fatal:|unhandled\s+page\s+fault|wine:\s*unhandled|"
    r"\d+\.\d+:\w+:\w+:err:)",
    re.I,
)
_WINE_WARN_RE = re.compile(r"^(?:warn:|warning:|\d+\.\d+:\w+:\w+:warn:)", re.I)
_HEX_OR_NUM_RE = re.compile(r"\b(?:0x[0-9a-f]+|\d+(?:\.\d+)?)\b", re.I)
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z]:\\|/)[^\s,;]+")

_OP_LABELS: dict[str, str] = {
    "app": "Nadare (app log)",
    "background": "Background checks",
    "check_update": "Update check",
    "install": "Install",
    "launch": "Launch",
    "login": "Sign in",
    "media": "Media",
    "move": "Move game",
    "news": "News",
    "patch": "Patch",
    "predownload": "Pre-download",
    "remake_prefix": "Rebuild prefix",
    "remake-prefix": "Rebuild prefix",
    "repair": "Repair",
    "status": "Status check",
    "stop": "Stop",
    "update": "Update",
    "verify": "Verify files",
}

#: Default colours matching :mod:`nadare.gui.theme` (blue/black palette, no green).
DEFAULT_COLORS: dict[str, str] = {
    "accent": "#3d8bfd",
    "accent_hi": "#6ea8ff",
    "bad": "#ff8a8a",
    "border": "#2a3446",
    "dim": "#7d879f",
    "info": "#8ab4ff",
    "muted": "#8b93a6",
    "text": "#e6eaf2",
    "text_soft": "#c3cbd9",
    "warn": "#f5c86a",
}


@dataclass(frozen=True)
class RunSummary:
    """One row in the Logs dialog run list and its status strip metadata (#2516)."""

    log: logview.LogFile
    status: str  # running | failed | ok | interrupted | cancelled
    operation_label: str
    started: datetime | None
    ended: datetime | None
    when_text: str
    duration_secs: float | None
    duration_text: str
    note: str
    failure_reason: str = ""
    error_count: int = 0


@dataclass(frozen=True)
class LogEntry:
    """One parsed log line ready for filtering, collapsing and HTML rendering."""

    clock: str
    timestamp: datetime | None
    kind: str  # step | error | warn | nadare | progress | wine | game | end | dim
    text: str
    raw: str
    is_wine_noise: bool = False
    template: str = ""


@dataclass(frozen=True)
class CollapsedGroup:
    """Consecutive similar non-error entries folded into a clickable row."""

    group_id: str
    clock: str
    summary: str
    entries: tuple[LogEntry, ...]


def operation_label(operation: str) -> str:
    """Human-readable label for an operation slug."""
    key = (operation or "").strip().lower()
    if key in _OP_LABELS:
        return _OP_LABELS[key]
    return key.replace("_", " ").replace("-", " ").capitalize() or "Log"


def parse_iso_local(text: str) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a local naive :class:`datetime`."""
    raw = text.strip().replace(" ", "T")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def parse_header_time(text: str) -> datetime | None:
    """Extract the run start timestamp (local naive datetime) from log text."""
    first_ts: datetime | None = None
    for line in text.splitlines()[:12]:
        stripped = line.strip()
        if not stripped:
            continue
        m_started = _STARTED_FIELD_RE.match(stripped)
        if m_started:
            dt = parse_iso_local(m_started["ts"])
            if dt is not None:
                return dt
        if first_ts is None:
            m_hdr = _HEADER_RE.match(stripped)
            if m_hdr:
                first_ts = parse_iso_local(m_hdr["ts"])
    return first_ts


def _parse_duration_token(token: str) -> float | None:
    m = _DUR_PART_RE.fullmatch(token.strip())
    if not m:
        return None
    hours = int(m["h"] or 0)
    minutes = int(m["m"] or 0)
    seconds = int(m["s"] or 0)
    return float(hours * 3600 + minutes * 60 + seconds)


def format_when(when: datetime | None, now: datetime | None = None) -> str:
    """Readable date: ``Today 08:41``, ``Yesterday 21:14``, or ``Fri 12 Dec 13:29``."""
    if when is None:
        return ""
    ref = now or datetime.now()
    delta_days = (ref.date() - when.date()).days
    hm = when.strftime("%H:%M")
    if delta_days == 0:
        return f"Today {hm}"
    if delta_days == 1:
        return f"Yesterday {hm}"
    day_num = when.day
    return f"{when.strftime('%a')} {day_num} {when.strftime('%b')} {hm}"


def format_duration(seconds: float | None, *, running: bool = False) -> str:
    """Compact human duration such as ``1 s``, ``2 min so far``, ``2 h 14 min``."""
    if seconds is None:
        return ""
    secs = max(0, int(round(seconds)))
    suffix = " so far" if running else ""
    if secs < 60:
        return f"{secs} s{suffix}"
    mins, rem_s = divmod(secs, 60)
    if mins < 60:
        return f"{mins} min{suffix}"
    hours, rem_m = divmod(mins, 60)
    return f"{hours} h {rem_m} min{suffix}"


def format_age(when: datetime | None, now: datetime | None = None) -> str:
    """Short relative age for the status strip (e.g. ``2 min ago``, ``just now``)."""
    if when is None:
        return ""
    ref = now or datetime.now()
    secs = max(0, int((ref - when).total_seconds()))
    if secs < 10:
        return "just now"
    if secs < 60:
        return f"{secs} s ago"
    mins = secs // 60
    if mins < 60:
        return f"{mins} min ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours} h ago"
    days = hours // 24
    return f"{days} d ago"


def _parse_end_line(body: str) -> tuple[str, str, float | None]:
    """Parse ``[end] ...`` body into ``(status, note, duration_secs)``."""
    dur: float | None = None
    m_dur = _END_DUR_KV_RE.search(body) or _END_AFTER_RE.search(body)
    if m_dur:
        dur = _parse_duration_token(m_dur["dur"])

    m_outcome = _END_OUTCOME_RE.search(body)
    if m_outcome:
        outcome = m_outcome["outcome"]
        if outcome == "ok":
            return "ok", "Exited normally", dur
        if outcome == "cancelled":
            return "cancelled", "Cancelled by user", dur
        if outcome == "failed":
            m_reason = _END_REASON_KV_RE.search(body)
            if m_reason:
                return "failed", m_reason["reason"].strip(), dur
            m_exit = _END_EXIT_RE.search(body)
            m_sig = _END_SIGNAL_RE.search(body)
            if m_exit:
                code = m_exit["code"]
                sig = f" ({m_sig['sig']})" if m_sig else ""
                return "failed", f"Exited with code {code}{sig}", dur
            return "failed", "Failed", dur

    low = body.lower()
    if low.startswith("failed:"):
        reason = body[len("failed:") :].strip()
        if m_dur:
            reason = re.sub(r"\s+after\s+(?:\d+h)?(?:\d+m)?\d+s\s*$", "", reason).strip()
        return "failed", reason or "Failed", dur
    if low.startswith("cancelled"):
        return "cancelled", "Cancelled by user", dur
    m_exit = _END_EXIT_RE.search(body)
    if m_exit:
        code = int(m_exit["code"])
        if code == 0:
            return "ok", "Exited normally", dur
        m_sig = _END_SIGNAL_RE.search(body)
        sig = f" ({m_sig['sig']})" if m_sig else ""
        return "failed", f"Exited with code {code}{sig}", dur
    return "ok", body.strip() or "Finished", dur


def _summarize_background(log_file: logview.LogFile, text: str, now: datetime) -> RunSummary:
    parts = [p for p in logview.sessions(text) if p.strip()]
    count = len(parts)
    started = parse_header_time(parts[-1]) if parts else datetime.fromtimestamp(log_file.mtime)
    failed_reason = ""
    errors = 0
    for part in parts:
        for line in part.splitlines():
            body = _OFFSET_RE.sub(r"\g<body>", line.strip())
            m_kind = _KIND_RE.match(body)
            if m_kind and m_kind["kind"] == "end":
                st, note, _ = _parse_end_line(m_kind["msg"])
                if st == "failed":
                    errors += 1
                    failed_reason = note
    if failed_reason:
        status = "failed"
        note = failed_reason
    else:
        status = "ok"
        noun = "check" if count == 1 else "checks"
        note = f"{count} {noun}, nothing to do" if count else "No checks yet"
    return RunSummary(
        log=log_file,
        status=status,
        operation_label=operation_label("background"),
        started=started,
        ended=datetime.fromtimestamp(log_file.mtime),
        when_text=format_when(started, now),
        duration_secs=None,
        duration_text="",
        note=note,
        failure_reason=failed_reason,
        error_count=errors,
    )


def _summarize_app_log(log_file: logview.LogFile, text: str, now: datetime) -> RunSummary:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    errors = sum(1 for ln in lines if " ERROR " in ln or " CRITICAL " in ln)
    when = datetime.fromtimestamp(log_file.mtime)
    note = f"{errors} error{'s' if errors != 1 else ''} logged" if errors else "App activity"
    return RunSummary(
        log=log_file,
        status="ok",
        operation_label=operation_label("app"),
        started=when,
        ended=when,
        when_text=format_when(when, now),
        duration_secs=None,
        duration_text="",
        note=note,
        failure_reason="",
        error_count=errors,
    )


def summarize_run(
    log_file: logview.LogFile,
    text: str | None = None,
    *,
    now: datetime | None = None,
    is_locked: bool | None = None,
) -> RunSummary:
    """Build a :class:`RunSummary` for a log file (#2516).

    ``is_locked`` is optional so #2504 can pass the real ``flock`` liveness probe;
    when ``None``, an unended run modified within :data:`RUNNING_MTIME_WINDOW_S`
    is treated as ``running`` and older unended runs as ``interrupted``.
    """
    ref_now = now or datetime.now()
    if text is None:
        text = logview.read_head_and_tail(log_file.path, head_bytes=8192, tail_bytes=32768)

    if log_file.operation == "background":
        return _summarize_background(log_file, text, ref_now)
    if log_file.operation == "app":
        return _summarize_app_log(log_file, text, ref_now)

    # For multi-session legacy flat files, summarise the latest session.
    parts = [p for p in logview.sessions(text) if p.strip()]
    session = parts[-1] if parts else text
    started = parse_header_time(session) or datetime.fromtimestamp(log_file.mtime)

    last_offset: float | None = None
    end_info: tuple[str, str, float | None] | None = None
    last_error = ""
    last_progress = ""
    last_step = ""
    errors = 0

    for raw_line in session.splitlines():
        stripped = raw_line.strip()
        if not stripped or _HEADER_RE.match(stripped):
            continue
        body = stripped
        m_off = _OFFSET_RE.match(stripped)
        if m_off:
            last_offset = float(m_off["sec"])
            body = m_off["body"].strip()
        m_kind = _KIND_RE.match(body)
        if m_kind:
            kind = m_kind["kind"].lower()
            msg = m_kind["msg"].strip()
            if kind == "end":
                end_info = _parse_end_line(msg)
            elif kind == "error" or kind.startswith("error/"):
                errors += 1
                last_error = msg
            elif kind == "progress":
                last_progress = msg
            elif kind == "step":
                last_step = msg
            continue
        if body.lower().startswith("error:"):
            errors += 1
            last_error = body[6:].strip()

    if end_info is not None:
        status, note, dur = end_info
        if dur is None:
            dur = last_offset
        if status == "failed" and last_error and note in {"Failed", ""}:
            note = last_error
        failure_reason = note if status == "failed" else ""
        if status == "failed" and errors == 0:
            errors = 1
        ended = (
            started + timedelta(seconds=dur)
            if (started is not None and dur is not None)
            else datetime.fromtimestamp(log_file.mtime)
        )
        return RunSummary(
            log=log_file,
            status=status,
            operation_label=operation_label(log_file.operation),
            started=started,
            ended=ended,
            when_text=format_when(started, ref_now),
            duration_secs=dur,
            duration_text=format_duration(dur, running=False),
            note=note,
            failure_reason=failure_reason,
            error_count=errors,
        )

    # No [end] line: distinguish live run vs interrupted run.
    if is_locked is not None:
        is_running = bool(is_locked)
    else:
        age_s = ref_now.timestamp() - log_file.mtime
        is_running = age_s <= RUNNING_MTIME_WINDOW_S

    if is_running:
        dur = max(0.0, (ref_now - started).total_seconds()) if started else last_offset
        note = _clean_progress_note(last_progress) or last_step or "In progress"
        return RunSummary(
            log=log_file,
            status="running",
            operation_label=operation_label(log_file.operation),
            started=started,
            ended=None,
            when_text=format_when(started, ref_now),
            duration_secs=dur,
            duration_text=format_duration(dur, running=True),
            note=note,
            failure_reason="",
            error_count=errors,
        )

    dur = last_offset
    if dur is None and started is not None:
        delta = log_file.mtime - started.timestamp()
        dur = delta if delta >= 0 else None
    note = last_error or "Ended unexpectedly"
    return RunSummary(
        log=log_file,
        status="interrupted",
        operation_label=operation_label(log_file.operation),
        started=started,
        ended=datetime.fromtimestamp(log_file.mtime),
        when_text=format_when(started, ref_now),
        duration_secs=dur,
        duration_text=format_duration(dur, running=False),
        note=note,
        failure_reason=last_error,
        error_count=errors,
    )


def _clean_progress_note(msg: str) -> str:
    if not msg:
        return ""
    return re.sub(r"^download:\s*", "", msg, flags=re.I).strip()


# ---- line parsing & nadare.log merging -------------------------------------------------------


def _normalize_template(kind: str, text: str) -> str:
    if kind == "progress":
        return "progress"
    m_patch = _PATCH_SKIP_RE.match(text)
    if m_patch:
        return f"patch_skip:{m_patch['reason'].strip().lower()}"
    if kind == "wine":
        return "wine_noise"
    norm = _PATH_TOKEN_RE.sub("<path>", text)
    norm = _HEX_OR_NUM_RE.sub("<n>", norm)
    return f"{kind}:{norm.strip().lower()}"


def _classify_body(body: str) -> tuple[str, str, bool]:
    """Return ``(kind, display_text, is_wine_noise)`` for a line body."""
    m_kind = _KIND_RE.match(body)
    if m_kind:
        raw_kind = m_kind["kind"].lower()
        msg = m_kind["msg"].strip()
        if raw_kind == "step":
            return "step", msg, False
        if raw_kind == "end":
            return "end", _format_end_display(msg), False
        if raw_kind == "progress":
            return "progress", msg, False
        if raw_kind == "error" or raw_kind.startswith("error/"):
            return "error", msg, False
        if raw_kind == "warn" or raw_kind.startswith("warn/"):
            return "warn", msg, False
        if raw_kind.startswith(("info/", "debug/")):
            return "nadare", msg, False
        if raw_kind == "status":
            return "step", msg, False
        # [log] or other game/runner output
        return _classify_untagged(msg)

    return _classify_untagged(body)


def _classify_untagged(msg: str) -> tuple[str, str, bool]:
    if _WINE_ERR_RE.match(msg):
        clean = re.sub(r"^error:\s*", "", msg, flags=re.I).strip()
        return "error", clean or msg, False
    if _WINE_WARN_RE.match(msg):
        return "warn", msg, False
    if _WINE_NOISE_RE.match(msg):
        return "wine", msg, True
    if "unhandled page fault" in msg.lower() or "traceback (most recent call last)" in msg.lower():
        return "error", msg, False
    return "game", msg, False


def _format_end_display(msg: str) -> str:
    status, note, dur = _parse_end_line(msg)
    dur_str = format_duration(dur) if dur is not None else ""
    if status == "failed":
        return f"Failed after {dur_str}: {note}" if dur_str else f"Failed: {note}"
    if status == "cancelled":
        return f"Cancelled after {dur_str}" if dur_str else "Cancelled"
    if dur_str:
        return f"Finished after {dur_str}"
    return note or "Finished"


def _parse_app_log_entries(
    app_log_text: str,
    window_start: datetime | None,
    window_end: datetime | None,
) -> list[LogEntry]:
    if not app_log_text:
        return []
    pad = timedelta(seconds=APP_LOG_WINDOW_PAD_S)
    lo = window_start - pad if window_start is not None else None
    hi = window_end + pad if window_end is not None else None
    out: list[LogEntry] = []
    for raw_line in app_log_text.splitlines():
        m = _APP_LINE_RE.match(raw_line)
        if not m:
            continue
        ts = parse_iso_local(m["ts"])
        if ts is None:
            continue
        if lo is not None and ts < lo:
            continue
        if hi is not None and ts > hi:
            continue
        level = m["level"].upper()
        msg = m["msg"].strip()
        kind = "error" if level in {"ERROR", "CRITICAL"} else "nadare"
        out.append(
            LogEntry(
                clock=ts.strftime("%H:%M:%S"),
                timestamp=ts,
                kind=kind,
                text=msg,
                raw=raw_line,
                is_wine_noise=False,
                template=_normalize_template(kind, msg),
            )
        )
    return out


def parse_run_lines(
    text: str,
    *,
    app_log_text: str | None = None,
    include_app_log: bool = False,
    run_start: datetime | None = None,
    run_end: datetime | None = None,
) -> list[LogEntry]:
    """Parse run log text into :class:`LogEntry` records with computed clock times (#2516)."""
    if not text and not (include_app_log and app_log_text):
        return []

    current_start = run_start or parse_header_time(text)
    entries: list[LogEntry] = []
    last_ts: datetime | None = current_start

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        m_hdr = _HEADER_RE.match(stripped)
        if m_hdr:
            hdr_ts = parse_iso_local(m_hdr["ts"])
            if hdr_ts is not None:
                current_start = hdr_ts
                last_ts = hdr_ts
            continue
        # Skip v2 metadata header fields when present below =====.
        if re.match(r"^(?:run_id|started|pid|build):\s*", stripped):
            m_st = _STARTED_FIELD_RE.match(stripped)
            if m_st:
                st_ts = parse_iso_local(m_st["ts"])
                if st_ts is not None:
                    current_start = st_ts
                    last_ts = st_ts
            continue

        # App log file viewed directly?
        m_app = _APP_LINE_RE.match(raw_line)
        if m_app:
            ts = parse_iso_local(m_app["ts"])
            level = m_app["level"].upper()
            msg = f"{m_app['logger'].strip()}: {m_app['msg'].strip()}"
            kind = (
                "error"
                if level in {"ERROR", "CRITICAL"}
                else ("warn" if level == "WARNING" else "nadare")
            )
            entries.append(
                LogEntry(
                    clock=ts.strftime("%H:%M:%S") if ts else "",
                    timestamp=ts,
                    kind=kind,
                    text=msg,
                    raw=raw_line,
                    is_wine_noise=False,
                    template=_normalize_template(kind, msg),
                )
            )
            if ts is not None:
                last_ts = ts
            continue

        m_off = _OFFSET_RE.match(stripped)
        if m_off:
            offset_s = float(m_off["sec"])
            body = m_off["body"].strip()
            ts = current_start + timedelta(seconds=offset_s) if current_start is not None else None
            clock = ts.strftime("%H:%M:%S") if ts is not None else f"+{offset_s:.1f}s"
            if ts is not None:
                last_ts = ts
        else:
            body = stripped
            ts = last_ts
            clock = ""

        kind, display, wine_noise = _classify_body(body)
        entries.append(
            LogEntry(
                clock=clock,
                timestamp=ts,
                kind=kind,
                text=display,
                raw=raw_line,
                is_wine_noise=wine_noise,
                template=_normalize_template(kind, display),
            )
        )

    if include_app_log and app_log_text and current_start is not None:
        win_end = run_end or last_ts or current_start
        app_entries = _parse_app_log_entries(app_log_text, current_start, win_end)
        if app_entries:
            # Stable chronological merge keeping run lines in original order on ties.
            tagged: list[tuple[datetime, int, int, LogEntry]] = []
            fallback_ts = current_start
            for idx, e in enumerate(entries):
                tagged.append((e.timestamp or fallback_ts, 1, idx, e))
            for idx, e in enumerate(app_entries):
                tagged.append((e.timestamp or fallback_ts, 0, idx, e))
            tagged.sort(key=lambda item: (item[0], item[1], item[2]))
            entries = [item[3] for item in tagged]

    return entries


# ---- filtering & collapsing ------------------------------------------------------------------


def filter_entries(
    entries: Iterable[LogEntry],
    *,
    level_filter: str = "all",
    hide_wine_noise: bool = True,
    query: str = "",
) -> list[LogEntry]:
    """Filter parsed entries by severity preset, Wine/DXVK noise toggle, and search text."""
    wanted = query.lower().strip()
    out: list[LogEntry] = []
    for entry in entries:
        if hide_wine_noise and entry.is_wine_noise:
            continue
        if level_filter == "steps":
            if entry.kind not in {"step", "error", "warn", "end", "nadare"}:
                continue
        elif level_filter == "errors":
            if entry.kind == "end":
                if not entry.text.lower().startswith("failed"):
                    continue
            elif entry.kind != "error":
                continue
        if wanted and wanted not in entry.text.lower() and wanted not in entry.raw.lower():
            continue
        out.append(entry)
    return out


def _group_summary(entries: list[LogEntry]) -> str:
    first = entries[0]
    count = len(entries)
    if first.kind == "progress":
        return "Download progress" if "download" in first.text.lower() else "Progress"
    if first.is_wine_noise or first.kind == "wine":
        return "Wine/DXVK info"
    m_patch = _PATCH_SKIP_RE.match(first.text)
    if m_patch:
        return f"{count} patches skipped: {m_patch['reason'].strip()}"
    sample = first.text
    if len(sample) > 90:
        sample = sample[:87].rstrip() + "…"
    return sample


def collapse_entries(entries: Iterable[LogEntry]) -> list[LogEntry | CollapsedGroup]:
    """Fold consecutive same-kind, same-template lines into clickable groups.

    Errors, steps and ``[end]`` lines never fold (#2516).
    """
    seq = list(entries)
    out: list[LogEntry | CollapsedGroup] = []
    index = 0
    while index < len(seq):
        entry = seq[index]
        if entry.kind in {"error", "step", "end"}:
            out.append(entry)
            index += 1
            continue

        # Collect consecutive entries with matching kind & template.
        end = index + 1
        while end < len(seq):
            nxt = seq[end]
            if nxt.kind in {"error", "step", "end"}:
                break
            if entry.is_wine_noise and nxt.is_wine_noise:
                end += 1
                continue
            if nxt.kind == entry.kind and nxt.template == entry.template:
                end += 1
                continue
            break

        run = seq[index:end]
        min_fold = (
            2
            if (
                entry.kind in {"progress", "wine"}
                or entry.is_wine_noise
                or entry.template.startswith("patch_skip:")
            )
            else 3
        )
        if len(run) >= min_fold:
            summary = _group_summary(run)
            digest = hashlib.sha1(
                f"{index}:{run[0].clock}:{run[0].template}:{len(run)}".encode()
            ).hexdigest()[:10]
            out.append(
                CollapsedGroup(
                    group_id=digest,
                    clock=run[0].clock,
                    summary=summary,
                    entries=tuple(run),
                )
            )
        else:
            out.extend(run)
        index = end
    return out


# ---- HTML rendering --------------------------------------------------------------------------


def render_run_html(
    items: Iterable[LogEntry | CollapsedGroup],
    *,
    expanded_groups: Iterable[str] = (),
    colors: Mapping[str, str] | None = None,
) -> str:
    """Render entries and collapsed groups as a wrapped, colour-coded HTML table."""
    palette = dict(DEFAULT_COLORS)
    if colors:
        palette.update(colors)
    expanded = set(expanded_groups)

    kind_color = {
        "step": palette["info"],
        "error": palette["bad"],
        "warn": palette["warn"],
        "nadare": palette["accent_hi"],
        "progress": palette["muted"],
        "wine": palette["dim"],
        "game": palette["text_soft"],
        "dim": palette["dim"],
        "end": palette["accent"],
    }
    kind_tag = {
        "step": "STEP",
        "error": "ERROR",
        "warn": "NOTE",
        "nadare": "NADARE",
        "end": "END",
    }

    item_list = list(items)
    if not item_list:
        return (
            f'<div style="color:{palette["muted"]}; padding:12px;">'
            "No log lines match the current filter.</div>"
        )

    has_clock = any((it.clock if isinstance(it, LogEntry) else it.clock) for it in item_list)
    has_rich = any(isinstance(it, CollapsedGroup) or it.kind != "game" for it in item_list)
    if not has_clock and not has_rich:
        plain_rows = [
            f'<div style="color:{palette["text_soft"]};">{_html.escape(it.text)}</div>'
            for it in item_list
            if isinstance(it, LogEntry)
        ]
        return (
            '<div style="font-family:monospace; font-size:12px;">' + "".join(plain_rows) + "</div>"
        )

    rows: list[str] = []
    err_idx = 0

    def _entry_row(entry: LogEntry, indent: bool = False) -> str:
        nonlocal err_idx
        color = kind_color.get(entry.kind, palette["text_soft"])
        if entry.kind == "end" and entry.text.lower().startswith("failed"):
            color = palette["bad"]
        tag = kind_tag.get(entry.kind, "")
        anchor = ""
        if entry.kind == "error" or (
            entry.kind == "end" and entry.text.lower().startswith("failed")
        ):
            anchor = f'<a name="err-{err_idx}"></a>'
            err_idx += 1
        tag_html = (
            f'<span style="color:{color}; font-size:10px; border:1px solid {color};">'
            f"&nbsp;{tag}&nbsp;</span>&nbsp;"
            if tag
            else ""
        )
        pad = "padding-left:18px; " if indent else ""
        text_esc = _html.escape(entry.text)
        if has_clock:
            clock_esc = _html.escape(entry.clock)
            return (
                f'<tr><td style="color:{palette["dim"]}; padding-right:10px; white-space:nowrap;" '
                f'valign="top">{anchor}{clock_esc}</td>'
                f'<td style="color:{color}; {pad}word-wrap:break-word;">'
                f"{tag_html}{text_esc}</td></tr>"
            )
        return (
            f'<tr><td style="color:{color}; {pad}word-wrap:break-word;">'
            f"{anchor}{tag_html}{text_esc}</td></tr>"
        )

    for item in item_list:
        if isinstance(item, CollapsedGroup):
            is_open = item.group_id in expanded
            arrow = "▾" if is_open else "▸"
            hint = "click to hide" if is_open else "click to show"
            count = len(item.entries)
            link_cell = (
                f'<td style="color:{palette["muted"]};">'
                f'<a href="group:{item.group_id}" '
                f'style="color:{palette["muted"]}; text-decoration:none;">'
                f"{arrow}&nbsp;<u>{_html.escape(item.summary)}</u></a> "
                f'<span style="color:{palette["dim"]};">({count} lines, {hint})</span>'
                f"</td>"
            )
            if has_clock:
                td_style = f"color:{palette['dim']}; padding-right:10px; white-space:nowrap;"
                rows.append(
                    f'<tr><td style="{td_style}" '
                    f'valign="top">{_html.escape(item.clock)}</td>{link_cell}</tr>'
                )
            else:
                rows.append(f"<tr>{link_cell}</tr>")
            if is_open:
                for inner in item.entries:
                    rows.append(_entry_row(inner, indent=True))
        else:
            rows.append(_entry_row(item))

    return (
        '<table cellspacing="0" cellpadding="3" '
        'style="font-family:monospace; font-size:12px; width:100%;">' + "".join(rows) + "</table>"
    )


def count_error_anchors(items: Iterable[LogEntry | CollapsedGroup]) -> int:
    """How many ``err-N`` anchors :func:`render_run_html` emits for ``items``."""
    count = 0
    for item in items:
        if isinstance(item, CollapsedGroup):
            continue
        if item.kind == "error" or (item.kind == "end" and item.text.lower().startswith("failed")):
            count += 1
    return count


__all__ = [
    "APP_LOG_WINDOW_PAD_S",
    "DEFAULT_COLORS",
    "RUNNING_MTIME_WINDOW_S",
    "CollapsedGroup",
    "LogEntry",
    "RunSummary",
    "collapse_entries",
    "count_error_anchors",
    "filter_entries",
    "format_age",
    "format_duration",
    "format_when",
    "operation_label",
    "parse_header_time",
    "parse_iso_local",
    "parse_run_lines",
    "render_run_html",
    "summarize_run",
]
