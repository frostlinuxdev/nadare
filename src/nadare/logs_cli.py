# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""``nadare logs`` CLI subcommands: timeline, list, bundle, path (#2510)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import paths

if TYPE_CHECKING:
    from .core import timeline

_REL_SINCE_RE = re.compile(r"^(?P<num>\d+)(?P<unit>[smhd])$", re.I)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Attach ``timeline``, ``list``, ``bundle`` and ``path`` subcommands to ``logs`` (#2510)."""
    sub = parser.add_subparsers(dest="logs_action", metavar="{timeline,list,bundle,path}")

    tl = sub.add_parser(
        "timeline",
        help="show a game's chronological timeline",
        description="Show one game's merged chronological log timeline.",
    )
    tl.add_argument("-p", "--profile", default=None, help="profile name (default: active/all)")
    tl.add_argument(
        "--since",
        default=None,
        help="only show events since a relative duration (e.g. 2h, 30m, 7d) or ISO date",
    )
    tl.add_argument("--run", default=None, help="filter to 'latest' or a run_id prefix")
    tl.add_argument(
        "--level",
        choices=("debug", "info", "warn", "error"),
        default=None,
        help="minimum severity level",
    )
    tl.add_argument(
        "--source",
        default=None,
        help="comma-separated sources: nadare,wine,game,bg,system",
    )
    tl.add_argument("--detailed", action="store_true", help="include progress and Wine/DXVK detail")
    tl.add_argument(
        "--include-game-logs",
        action="store_true",
        help="inline head+tail excerpts of attached game logs",
    )
    tl.add_argument("--raw", action="store_true", help="disable redaction of paths/usernames")
    tl.add_argument("--json", action="store_true", help="emit NDJSON TimelineEvent records")
    tl.add_argument(
        "-f", "--follow", action="store_true", help="follow a running run until interrupted"
    )

    lst = sub.add_parser(
        "list",
        help="list recorded runs",
        description="List recorded game runs with status, duration and size.",
    )
    lst.add_argument("-p", "--profile", default=None, help="profile name")
    lst.add_argument("--all", action="store_true", help="include all games")
    lst.add_argument("--json", action="store_true", help="machine-readable JSON output")

    bnd = sub.add_parser(
        "bundle",
        help="save the unified diagnostic zip",
        description="Save the unified 8 MiB diagnostic bundle (.zip).",
    )
    bnd.add_argument("-p", "--profile", default=None, help="profile name")
    bnd.add_argument("-o", "--output", type=Path, default=None, help="destination .zip path")
    bnd.add_argument("--all", action="store_true", help="include all games")
    bnd.add_argument("--no-redact", action="store_true", help="keep usernames and paths unredacted")

    pth = sub.add_parser(
        "path",
        help="print the real logs folder path",
        description="Print the real logs directory path (useful inside Flatpak).",
    )
    pth.add_argument("-p", "--profile", default=None, help="profile name")
    pth.add_argument("--app", action="store_true", help="print the top-level logs directory")


def parse_since(spec: str | None, *, now: datetime | None = None) -> datetime | None:
    """Parse ``--since`` (``2h``, ``30m``, ``7d``, or ISO date/timestamp) into UTC datetime."""
    from .core import timeline

    if not spec:
        return None
    ref = now or datetime.now(UTC)
    m = _REL_SINCE_RE.fullmatch(spec.strip())
    if m:
        unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[m["unit"].lower()]
        try:
            return ref - timedelta(**{unit: int(m["num"])})
        except (OverflowError, ValueError) as exc:  # older than any date: refused like other typos
            raise ValueError(f"invalid --since value: {spec!r}") from exc
    parsed = timeline.parse_utc(spec)
    if parsed is not None:
        return parsed
    try:
        d = date.fromisoformat(spec.strip())
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    except ValueError as exc:
        raise ValueError(f"invalid --since value: {spec!r}") from exc


def _silence_broken_pipe() -> None:
    try:
        if sys.stdout is not sys.__stdout__ or sys.stdout.fileno() != 1:
            return
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, 1)
        finally:
            os.close(devnull)
    except (OSError, ValueError, AttributeError):
        pass


def _safe_print(text: str) -> bool:
    """Print ``text``; return ``False`` on ``BrokenPipeError`` after silencing stdout."""
    try:
        print(text, flush=True)
        return True
    except BrokenPipeError:
        _silence_broken_pipe()
        return False


def _game_folders_map(config: Any) -> dict[str, tuple[Path | None, Path | None]]:
    from .core import gamelogs

    out: dict[str, tuple[Path | None, Path | None]] = {}
    profiles = getattr(config, "profiles", None) or {}
    for name, data in profiles.items():
        if isinstance(data, dict):
            out[str(name)] = gamelogs.folders(data, name=str(name))
    return out


def _resolve_scope(args: argparse.Namespace, config: Any) -> str | None:
    if getattr(args, "all", False):
        return None
    prof = getattr(args, "profile", None)
    if prof:
        return str(prof)
    return None


def _filter_runs(tl: timeline.GameTimeline, *, run_spec: str | None) -> timeline.GameTimeline:
    from .core import timeline

    if not run_spec:
        return tl
    spec = run_spec.strip().lower()
    if spec == "latest":
        chosen = tl.runs[:1]
    else:
        chosen = tuple(r for r in tl.runs if r.run_id and r.run_id.lower().startswith(spec))
    return timeline.GameTimeline(profile=tl.profile, runs=chosen, orphan_events=())


def _run_timeline(args: argparse.Namespace, config: Any, logs_dir: Path) -> int:
    from .core import timeline

    profile = _resolve_scope(args, config)
    profiles = list((getattr(config, "profiles", None) or {}).keys())
    try:
        since_dt = parse_since(args.since)
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2

    sources: set[str] | None = None
    if args.source:
        sources = {part.strip().lower() for part in args.source.split(",") if part.strip()}

    redact = not bool(args.raw)
    mode = "detailed" if args.detailed else "summary"

    def _collect() -> tuple[timeline.GameTimeline, list[timeline.TimelineEvent]]:
        tl = timeline.build_timeline(
            profiles,
            logs_dir,
            profile=profile,
            game_folders=_game_folders_map(config),
            include_app_log=True,
            include_system=True,
        )
        tl = _filter_runs(tl, run_spec=args.run)
        evs = timeline.filter_timeline_events(
            tl.all_events(),
            mode=mode,
            min_level=args.level,
            sources=sources,
            since=since_dt,
        )
        return tl, evs

    def text_line(ev: timeline.TimelineEvent, fmt: str) -> str:
        source, msg = ev.source, ev.msg
        if redact:
            source, msg = ev.shared_label(source), ev.shared_label(msg)
        ts = ev.ts.astimezone().strftime(fmt)
        return f"{ts}  {source:<14}  [{ev.level}] {msg}"

    tl, evs = _collect()

    if args.json:
        for ev in evs:
            if not _safe_print(json.dumps(ev.to_dict(redact=redact), ensure_ascii=False)):
                return 0
    elif args.level or sources or since_dt or args.run:
        for ev in evs:
            if not _safe_print(text_line(ev, "%Y-%m-%d %H:%M:%S")):
                return 0
    else:
        rendered = timeline.render_timeline_text(
            tl,
            redact=redact,
            detailed=bool(args.detailed),
            include_game_logs=bool(args.include_game_logs),
        )
        if not _safe_print(rendered.rstrip("\n")):
            return 0

    if not args.follow:
        return 0

    seen = {(e.ts, e.run_id, e.seq, e.msg) for e in evs}
    try:
        while True:
            time.sleep(1.0)
            _tl2, evs2 = _collect()
            for ev in evs2:
                key = (ev.ts, ev.run_id, ev.seq, ev.msg)
                if key in seen:
                    continue
                seen.add(key)
                if args.json:
                    line = json.dumps(ev.to_dict(redact=redact), ensure_ascii=False)
                else:
                    line = text_line(ev, "%H:%M:%S")
                if not _safe_print(line):
                    return 0
    except KeyboardInterrupt:
        return 0


def _run_list(args: argparse.Namespace, config: Any, logs_dir: Path) -> int:
    from .core import logfmt, timeline

    profile = _resolve_scope(args, config)
    profiles = list((getattr(config, "profiles", None) or {}).keys())
    tl = timeline.build_timeline(
        profiles,
        logs_dir,
        profile=profile,
        include_app_log=False,
        include_system=False,
    )
    rows = []
    for run in tl.runs:
        rows.append(
            {
                "run_id": run.run_id or "-",
                "state": run.status,
                "game": run.profile or run.game_id,
                "op": run.op,
                "started": run.started.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "duration": logfmt.format_duration(
                    run.duration_secs, running=(run.status == "running")
                ),
                "size": run.size,
            }
        )
    if getattr(args, "json", False):
        _safe_print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        _safe_print("No runs recorded.")
        return 0
    header = (
        f"{'RUN_ID':<8} {'STATE':<12} {'GAME':<16} {'OP':<12} {'STARTED':<20} {'DURATION':<12} SIZE"
    )
    if not _safe_print(header):
        return 0
    for r in rows:
        line = (
            f"{r['run_id']:<8} {r['state']:<12} {r['game']:<16} {r['op']:<12} "
            f"{r['started']:<20} {r['duration']:<12} {r['size']}"
        )
        if not _safe_print(line):
            return 0
    return 0


def _run_bundle(args: argparse.Namespace, config: Any, logs_dir: Path) -> int:
    from . import doctor
    from .core import logview, report

    profile = _resolve_scope(args, config)
    profiles = list((getattr(config, "profiles", None) or {}).keys())
    label = report.shared_game(profile) if profile else "all"
    target = args.output or Path.cwd() / (
        f"nadare-diagnostics-{label}-{date.today().isoformat()}.zip"
    )
    redact = not bool(args.no_redact)
    try:
        rep_txt = report.build_report(
            config.data,
            profile_name=profile or "",
            logs_path=logs_dir,
            doctor_text=doctor.doctor_text(config),
            config_path=getattr(config, "path", None),
        )
    except Exception:  # noqa: BLE001 - bundle still writes even if doctor fails
        rep_txt = None
    try:
        logview.diagnostic_bundle(
            profiles,
            logs_dir,
            target,
            profile=profile,
            redact=redact,
            game_folders=_game_folders_map(config),
            report_text=rep_txt,
            config=getattr(config, "data", None),
            config_path=getattr(config, "path", None),
        )
    except OSError as exc:
        print(f"[error] cannot write diagnostic bundle: {exc}", file=sys.stderr)
        return 1
    _safe_print(str(target))
    return 0


def _run_path(args: argparse.Namespace, _config: Any, logs_dir: Path) -> int:
    from .core import runlog

    if getattr(args, "app", False) or not getattr(args, "profile", None):
        _safe_print(str(logs_dir))
    else:
        _safe_print(str(logs_dir / runlog.game_id(str(args.profile))))
    return 0


def run(args: argparse.Namespace, config: Any) -> int:
    """Dispatch ``nadare logs <action>`` (#2510)."""
    logs_dir = paths.logs_dir()
    action = getattr(args, "logs_action", None) or "list"
    if action == "timeline":
        return _run_timeline(args, config, logs_dir)
    if action == "bundle":
        return _run_bundle(args, config, logs_dir)
    if action == "path":
        return _run_path(args, config, logs_dir)
    return _run_list(args, config, logs_dir)


__all__ = ["add_arguments", "parse_since", "run"]
