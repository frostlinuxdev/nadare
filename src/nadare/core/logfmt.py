# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Names, times and end lines of a run, as the Logs dialog words them (#2516)."""

from __future__ import annotations

import re
from datetime import datetime

_END_AFTER_RE = re.compile(r"\bafter\s+(?P<dur>(?:\d+h)?(?:\d+m)?\d+s)\b")
_END_DUR_KV_RE = re.compile(r"\bduration=(?P<dur>(?:\d+h)?(?:\d+m)?\d+s)\b")
_END_EXIT_RE = re.compile(r"\bexit=(?P<code>-?\d+)\b")
_END_SIGNAL_RE = re.compile(r"\bsignal=(?P<sig>[A-Z0-9_]+)\b")
_END_OUTCOME_RE = re.compile(r"\boutcome=(?P<outcome>[a-z]+)\b")
_END_REASON_KV_RE = re.compile(r"\breason=(?P<reason>.+)$")
_DUR_PART_RE = re.compile(r"(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?P<s>\d+)s")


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


def operation_label(operation: str) -> str:
    """Human-readable label for an operation slug."""
    key = (operation or "").strip().lower()
    if key in _OP_LABELS:
        return _OP_LABELS[key]
    return key.replace("_", " ").replace("-", " ").capitalize() or "Log"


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


# ---- line parsing & nadare.log merging -------------------------------------------------------


# ---- filtering & collapsing ------------------------------------------------------------------


# ---- HTML rendering --------------------------------------------------------------------------


__all__ = [
    "format_age",
    "format_duration",
    "format_when",
    "operation_label",
]
