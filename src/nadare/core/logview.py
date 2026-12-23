# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Read, filter and trim the logs shown by the in-app log viewer.

The GUI never parses log files itself: this module lists the app and
per-operation logs, tails them without cutting a line in half, splits them into
runs at the ``=====`` headers written by :mod:`nadare.gui.workers`, and trims old
runs before a new one starts.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import atomicfile, gamelogs, paths, report, runlog

#: The app's own rotating log and its numbered backups.
_APP_LOG = re.compile(r"^nadare\.log(?:\.\d+)?$")
_APP_LABEL = "Nadare (app log)"
_HEADER = re.compile(r"(?m)^=====")
_TAIL_NOTICE = "(older lines not shown)\n"


@dataclass(frozen=True)
class LogFile:
    """One log file on disk, as shown in the viewer's list."""

    path: Path
    label: str
    profile: str | None
    operation: str
    size: int
    mtime: float


def _parse_name(stem: str, profiles: Iterable[str]) -> tuple[str, str]:
    """Split ``<profile>-<operation>`` using the longest known profile name."""
    for name in sorted(profiles, key=len, reverse=True):
        if stem.startswith(f"{name}-"):
            return name, stem[len(name) + 1 :]
    profile, separator, operation = stem.partition("-")
    return profile, operation if separator else ""


def list_logs(
    profiles: Iterable[str],
    directory: Path | str | None = None,
    profile: str | None = None,
) -> list[LogFile]:
    """List app and per-operation logs newest first.

    ``profile`` restricts the result to exactly that profile; a longer profile
    name such as ``CZN-FRESH`` is never treated as ``CZN``.
    """
    folder = Path(directory) if directory is not None else paths.logs_dir()
    known = list(profiles)
    found: list[LogFile] = []
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []
    for path in entries:
        try:
            if not path.is_file():
                continue
            stat = path.stat()
        except OSError:
            continue
        if _APP_LOG.match(path.name):
            if profile is not None:
                continue
            found.append(
                LogFile(path, _APP_LABEL, None, "app", stat.st_size, stat.st_mtime)
            )
            continue
        if not path.name.endswith(".log"):
            continue
        stem = path.name[:-4]
        parsed_profile, operation = _parse_name(stem, known)
        if profile is not None and parsed_profile != profile:
            continue
        label = (
            f"{parsed_profile} · {operation}" if operation else parsed_profile
        )
        found.append(
            LogFile(
                path,
                label,
                parsed_profile,
                operation,
                stat.st_size,
                stat.st_mtime,
            )
        )
    found.extend(_game_folder_logs(entries, known, profile))
    found.sort(key=lambda item: item.mtime, reverse=True)
    return found


def _game_folder_logs(
    entries: Iterable[Path], known: list[str], profile: str | None
) -> list[LogFile]:
    """The runs in ``<logs>/<game-id>/`` folders, each under the profile its id belongs to."""
    by_id = {runlog.game_id(name): name for name in known}
    found: list[LogFile] = []
    for folder in entries:
        try:
            if not folder.is_dir():
                continue
            files = list(folder.iterdir())
        except OSError:
            continue
        owner = by_id.get(folder.name, folder.name)  # a removed game keeps its folder id
        if profile is not None and owner != profile:
            continue
        for path in files:
            operation = runlog.operation_of(path)
            if operation is None:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if not path.is_file():
                continue
            label = f"{owner} · {operation}"
            found.append(LogFile(path, label, owner, operation, stat.st_size, stat.st_mtime))
    return found


def read_tail_with_size(
    path: Path | str, max_bytes: int = 512 * 1024
) -> tuple[str, int, int]:
    """Like :func:`read_tail`, plus the read's end offset and trailing partial-line bytes.

    The offset comes from the same open handle that read the text, so a file growing
    between the read and a later ``stat`` cannot make a follower skip bytes.
    """
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            prefixed = start > 0
            if prefixed:
                handle.seek(start - 1)
                previous = handle.read(1)
                handle.seek(start)
                data = handle.read()
                if previous != b"\n":
                    newline = data.find(b"\n")
                    data = b"" if newline < 0 else data[newline + 1 :]
            else:
                handle.seek(0)
                data = handle.read()
            end = handle.tell()
    except OSError:
        return "", 0, 0
    partial = data[data.rfind(b"\n") + 1 :]
    text = data.decode("utf-8", errors="replace")
    return ((_TAIL_NOTICE + text) if prefixed else text, end, len(partial))


def read_tail(path: Path | str, max_bytes: int = 512 * 1024) -> str:
    """Return the end of ``path``, whole lines only, with a notice when cut."""
    return read_tail_with_size(path, max_bytes)[0]


def read_head_and_tail(
    path: Path | str, head_bytes: int = 64 * 1024, tail_bytes: int = 512 * 1024
) -> str:
    """Return ``path`` whole, or its start and its end with a line saying how much was cut.

    A launch log starts with what ran (the ``$`` command line, the runner, the env); a crash
    loop can fill megabytes after it, so a tail alone drops exactly those lines (#1725). Both
    parts keep whole lines only; neither is read past its budget.
    """
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return ""
    try:
        handle = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return ""
    try:
        with handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return ""
            size = handle.seek(0, os.SEEK_END)
            if size <= head_bytes + tail_bytes:
                handle.seek(0)
                return handle.read(size).decode("utf-8", errors="replace")
            handle.seek(0)
            head = handle.read(head_bytes)
            newline = head.rfind(b"\n")
            head = head[: newline + 1] if newline >= 0 else b""
            start = size - tail_bytes
            handle.seek(start - 1)
            tail = handle.read(tail_bytes + 1)
            if tail[:1] == b"\n":
                tail = tail[1:]
            else:
                newline = tail.find(b"\n")
                tail = b"" if newline < 0 else tail[newline + 1 :]
    except OSError:
        return ""
    cut = size - len(head) - len(tail)
    notice = f"… {cut} bytes cut …\n"
    return head.decode("utf-8", errors="replace") + notice + tail.decode("utf-8", errors="replace")


def has_session_header(text: str) -> bool:
    """True when ``text`` starts a new run (a ``=====`` header line)."""
    return bool(_HEADER.search(text))


def sessions(text: str) -> list[str]:
    """Split log text at ``=====`` lines, keeping any leading text as a session."""
    if not text:
        return []
    starts = [match.start() for match in _HEADER.finditer(text)]
    if not starts:
        return [text]
    parts: list[str] = []
    if starts[0] > 0:
        parts.append(text[: starts[0]])
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        parts.append(text[start:end])
    return parts


def filter_lines(text: str, needle: str, case: bool = False) -> str:
    """Keep only lines containing ``needle``; empty ``needle`` returns all."""
    if not needle:
        return text
    wanted = needle if case else needle.lower()
    kept = []
    for line in text.splitlines(keepends=True):
        haystack = line if case else line.lower()
        if wanted in haystack:
            kept.append(line)
    return "".join(kept)


def _write_atomic(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` through a private temporary file."""
    atomicfile.write(path, text, mode=0o600)


def trim_sessions(path: Path | str, max_bytes: int = 1_048_576) -> bool:
    """Drop the oldest runs until the file fits, always keeping the newest.

    Returns whether the file changed. A single run larger than ``max_bytes`` is
    left untouched rather than truncated in the middle.
    """
    target = Path(path)
    try:
        raw = target.read_bytes()
    except OSError:
        return False
    if len(raw) <= max_bytes:
        return False
    text = raw.decode("utf-8", errors="replace")
    parts = sessions(text)
    if len(parts) <= 1:
        return False
    keep = list(parts)
    while len(keep) > 1 and len("".join(keep).encode("utf-8")) > max_bytes:
        keep.pop(0)
    if len(keep) == len(parts):
        return False
    try:
        _write_atomic(target, "".join(keep))
    except OSError:
        return False
    return True


#: A phone number in international form (``+81 90-1234-5678``, ``+1 (555) 010-9999``,
#: ``+8613800138000``): a sign-in SDK prints it with no key in front (#2157).
_PHONE = re.compile(
    r"(?<![\w+])\+\d{1,3}(?:[ .\-]?\(\d{1,4}\))?(?:[ .\-]?\d{1,5}){1,6}(?![\w])"
)


def _phone(match: re.Match[str]) -> str:
    digits = sum(c.isdigit() for c in match[0])
    return "<phone>" if 8 <= digits <= 15 else match[0]


def redacted(text: str) -> str:
    """Hide the user's home path, username, hostname, email addresses and phone numbers (#2506)."""
    return report.redact_for_share(text)


#: What the logs window and the zip say when redaction is off (#2157).
REDACT_OFF_HINT = (
    "Unchecked, the logs keep your username, paths and any sign-in or account data a game "
    "wrote in its own logs: check them before you share them."
)


#: Each log in a bundle is cut to 2 MiB (whole lines), so a bundle stays small enough to attach
#: to an issue. A cut log keeps its first 64 KiB (a 32nd of a smaller cap) and then its end, so
#: it still shows what ran (#1725).
BUNDLE_FILE_BYTES = 2 * 1024 * 1024
BUNDLE_HEAD_BYTES = 64 * 1024


def bundle(
    profiles: Iterable[str],
    directory: Path | str | None,
    dest: Path | str,
    *,
    profile: str | None = None,
    redact: bool = True,
    max_bytes_per_file: int = BUNDLE_FILE_BYTES,
    game_folders: Mapping[str, tuple[Path | None, Path | None]] | None = None,
) -> int:
    """Write every listed log (see :func:`list_logs`) into one zip at ``dest``.

    ``game_folders`` maps a profile to its (install, prefix) folders: the logs the game, Proton
    and DXVK wrote there (see :mod:`gamelogs`) go in under ``<game-id>/game/``, for ``profile``
    only when one is given.

    Returns how many logs went in. Runs keep their game folder in the zip (old flat logs stay
    flat), a long log keeps its start and its end and, with ``redact``, has the username, paths and
    addresses hidden. A ``README.txt`` says what the bundle holds. The zip is written beside
    ``dest`` and moved into place, so a failure leaves no partial file.
    """
    import zipfile
    from datetime import datetime

    from .. import __version__

    head_bytes = min(BUNDLE_HEAD_BYTES, max_bytes_per_file // 32)
    tail_bytes = max_bytes_per_file - head_bytes
    target = Path(dest)
    base = Path(directory) if directory is not None else paths.logs_dir()
    logs = list_logs(profiles, directory, profile=profile)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    os.close(fd)
    tmp = Path(temporary)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            count = 0
            used: set[str] = set()
            for log in logs:
                text = read_head_and_tail(log.path, head_bytes, tail_bytes)
                try:  # a run keeps its game folder, so two games' "launch-...log" never collide
                    arcname = log.path.relative_to(base).as_posix()
                except ValueError:
                    arcname = log.path.name
                if redact:
                    # A profile name can be an address or a username (#914): hide it in the
                    # entry name too, and keep two names that hide to the same text apart.
                    arcname = redacted(arcname)
                    stem, dot, suffix = arcname.rpartition(".")
                    unique, number = arcname, 1
                    while unique in used or unique == "README.txt":
                        number += 1
                        unique = f"{stem}-{number}{dot}{suffix}" if dot else f"{arcname}-{number}"
                    arcname = unique
                used.add(arcname)
                zf.writestr(arcname, redacted(text) if redact else text)
                count += 1
            game_count = 0
            for owner, (install, prefix) in sorted((game_folders or {}).items()):
                if profile is not None and owner != profile:
                    continue
                for item in gamelogs.find(install, prefix):
                    text = read_head_and_tail(item.path, head_bytes, tail_bytes)
                    arcname = f"{runlog.game_id(owner)}/game/{item.name}"
                    if redact:
                        # An account id in a folder or file name is hidden too (#2157); two
                        # names that hide to the same text are both kept.
                        arcname = gamelogs.mask_name(redacted(arcname))
                        stem, dot, suffix = arcname.rpartition(".")
                        unique, number = arcname, 1
                        while unique in used:
                            number += 1
                            unique = (
                                f"{stem}-{number}{dot}{suffix}" if dot else f"{arcname}-{number}"
                            )
                        arcname = unique
                    if arcname in used:
                        continue
                    used.add(arcname)
                    zf.writestr(
                        arcname,
                        report.redact_for_share(text, game_log=True) if redact else text,
                    )
                    game_count += 1
            count += game_count
            hidden = (
                "Your username, home path, host name, public addresses and the sign-in and "
                "account data Nadare recognises are hidden."
                if redact
                else "Your username, paths and any sign-in or account data a game wrote are NOT "
                "hidden: check before you share it."
            )
            noun = "log file" if count == 1 else "log files"
            shown = (redacted(profile) if redact else profile) if profile else ""
            readme = (
                f"Nadare log bundle\n"
                f"Created: {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
                f"Nadare version: {__version__}\n"
                f"{count} {noun}"
                f"{f' for {shown}' if shown else ''}, each cut to its first "
                f"{head_bytes // 1024} KiB and its last "
                f"{tail_bytes // 1024} KiB.\n"
                f"{game_count} game {'log' if game_count == 1 else 'logs'} "
                f"(what the game, Proton and DXVK wrote themselves) under <game>/game/.\n"
                f"{hidden}\n"
            )
            zf.writestr("README.txt", readme)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return count


#: Unified diagnostic zip cap (8 MiB compressed, fits Discord free tier, #2509).
DIAGNOSTIC_ZIP_CAP_BYTES = 8 * 1024 * 1024


def _synthetic_run_footer(path: Path, text: str) -> str:
    if "[end]" in text:
        return ""
    run_state = runlog.run_state(path)
    if run_state == "running":
        return "\n--- [state: STILL RUNNING] ---\n"
    if run_state == "interrupted":
        return "\n--- [state: INTERRUPTED (no [end] line; process exited or was killed)] ---\n"
    return ""


def _unique_arcname(name: str, used: set[str]) -> str:
    stem, dot, suffix = name.rpartition(".")
    unique, number = name, 1
    while unique in used or unique in {"README.txt", "report.txt", "timeline.txt"}:
        number += 1
        unique = f"{stem}-{number}{dot}{suffix}" if dot else f"{name}-{number}"
    return unique


def diagnostic_bundle(
    profiles: Iterable[str],
    directory: Path | str | None,
    dest: Path | str,
    *,
    profile: str | None = None,
    redact: bool = True,
    max_zip_bytes: int = DIAGNOSTIC_ZIP_CAP_BYTES,
    max_bytes_per_file: int = BUNDLE_FILE_BYTES,
    game_folders: Mapping[str, tuple[Path | None, Path | None]] | None = None,
    report_text: str | None = None,
    config: Mapping[str, object] | None = None,
    config_path: Path | None = None,
    app_only: bool = False,
) -> int:
    """Write the unified diagnostic zip (README, report, timeline, and raw logs).

    ``app_only`` holds Nadare's own logs and nothing written by or for a game.

    Enforces ``max_zip_bytes`` (default 8 MiB compressed) by dropping the oldest raw runs first
    while never dropping ``README.txt``, ``report.txt``, ``timeline.txt``, ``raw/nadare.log``
    or the newest run (#2509).
    """
    import io
    import zipfile
    from datetime import UTC, datetime

    from .. import __version__
    from . import logging as nadare_logging
    from . import steamrt, timeline

    max_zip_bytes = min(max_zip_bytes, DIAGNOSTIC_ZIP_CAP_BYTES)
    head_bytes = min(BUNDLE_HEAD_BYTES, max(1024, max_bytes_per_file // 32))
    tail_bytes = max(1024, max_bytes_per_file - head_bytes)
    target = Path(dest)
    base = Path(directory) if directory is not None else paths.logs_dir()
    profile_list = list(profiles)
    if profile and profile not in profile_list:
        profile_list.append(profile)
    if app_only:
        profile, profile_list, game_folders = None, [], None
        tl = timeline.GameTimeline(
            profile=None, runs=(), orphan_events=tuple(timeline.parse_app_log(base))
        )
    else:
        tl = timeline.build_timeline(
            profile_list,
            base,
            profile=profile,
            game_folders=game_folders,
            include_app_log=True,
            include_system=True,
        )
    scope = profile or ("Nadare only" if app_only else "all")
    timeline_txt = timeline.render_timeline_text(
        tl, redact=redact, detailed=True, include_game_logs=False
    )

    if report_text is not None:
        rep_txt = report.redact_for_share(report_text) if redact else report_text
    elif config is not None:
        rep_txt = report.build_report(
            config,
            profile_name=profile or "",
            logs_path=base,
            config_path=config_path,
        )
    else:
        rep_txt = (
            f"# Nadare diagnostic report\n"
            f"Version: {__version__} ({runlog.build_kind()})\n"
            f"Profile: {scope}\n"
            f"Created (UTC): {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
            + "".join(f"{line}\n" for line in report.system_lines())
        )
        if redact:
            rep_txt = report.redact_for_share(rep_txt)

    used: set[str] = {"README.txt", "report.txt", "timeline.txt"}
    essential: list[tuple[str, str]] = [
        ("report.txt", rep_txt),
        ("timeline.txt", timeline_txt),
    ]

    # Always include raw/nadare.log (+ nadare.log.1 when nadare.log < 32 KiB).
    app_log = base / nadare_logging.DEFAULT_FILE
    if app_log.is_file() and not app_log.is_symlink():
        app_text = read_head_and_tail(app_log, head_bytes, tail_bytes)
        app_body = report.redact_for_share(app_text) if redact else app_text
        essential.append(("raw/nadare.log", app_body))
        used.add("raw/nadare.log")
        try:
            if app_log.stat().st_size < 32 * 1024:
                prev = base / f"{nadare_logging.DEFAULT_FILE}.1"
                if prev.is_file() and not prev.is_symlink():
                    prev_text = read_head_and_tail(prev, head_bytes, tail_bytes)
                    prev_body = report.redact_for_share(prev_text) if redact else prev_text
                    essential.append(("raw/nadare.log.1", prev_body))
                    used.add("raw/nadare.log.1")
        except OSError:
            pass

    for aux_name in (steamrt.LOG_NAME, nadare_logging.STACKS_FILE):
        aux_path = base / aux_name
        if aux_path.is_file() and not aux_path.is_symlink():
            aux_text = read_head_and_tail(aux_path, head_bytes, tail_bytes)
            arc = f"raw/{aux_name}"
            essential.append((arc, report.redact_for_share(aux_text) if redact else aux_text))
            used.add(arc)

    # Game run logs (newest first; newest run is essential, older runs are droppable oldest-first).
    game_logs_found = [
        lf
        for lf in ([] if app_only else list_logs(profile_list, base, profile=profile))
        if lf.operation != "app"
    ]
    newest_run_path = game_logs_found[0].path if game_logs_found else None
    droppable: list[tuple[float, str, str]] = []

    for lf in game_logs_found:
        text = read_head_and_tail(lf.path, head_bytes, tail_bytes)
        text += _synthetic_run_footer(lf.path, text)
        try:
            rel = lf.path.relative_to(base).as_posix()
        except ValueError:
            rel = lf.path.name
        arc = f"raw/{rel}"
        if redact:
            arc = _unique_arcname(report.redact_for_share(arc), used)
        else:
            arc = _unique_arcname(arc, used)
        used.add(arc)
        body = report.redact_for_share(text) if redact else text
        if lf.path == newest_run_path:
            essential.append((arc, body))
        else:
            droppable.append((lf.mtime, arc, body))

    attachments: list[tuple[float, str, str]] = []
    # Game-written logs (Unity/Unreal/DXVK/Proton + CZN stub), strictly for `profile` when given.
    for owner, (install, prefix) in sorted((game_folders or {}).items()):
        if profile is not None and owner != profile:
            continue
        gid = runlog.game_id(owner)
        for item in gamelogs.find(install, prefix):
            text = read_head_and_tail(item.path, head_bytes, tail_bytes)
            arc = f"raw/{gid}/game/{item.name}"
            if redact:
                arc = _unique_arcname(gamelogs.mask_name(report.redact_for_share(arc)), used)
                body = report.redact_for_share(text, game_log=True)
            else:
                arc = _unique_arcname(arc, used)
                body = text
            used.add(arc)
            attachments.append((item.mtime, arc, body))
        stubs = [base / f"{owner}-czn-stub.log"]
        if prefix:
            stubs.append(Path(prefix) / f"{owner}-czn-stub.log")
        for stub in stubs:
            if stub.is_symlink() or not stub.is_file():
                continue
            text = read_head_and_tail(stub, head_bytes, tail_bytes)
            arc = f"raw/{gid}/game/{stub.name}"
            arc = _unique_arcname(
                gamelogs.mask_name(report.redact_for_share(arc)) if redact else arc, used
            )
            used.add(arc)
            body = report.redact_for_share(text, game_log=True) if redact else text
            essential.append((arc, body))

    # Sort droppable oldest-first so popping index 0 drops the oldest raw run first.
    droppable.sort(key=lambda item: item[0])
    kept_droppable = list(droppable)
    dropped_count = 0
    attachments.sort(key=lambda item: item[0])
    omitted = 0
    shortened: set[str] = set()

    def _build_bytes(extra_entries: list[tuple[float, str, str]], dropped: int) -> bytes:
        buf = io.BytesIO()
        hidden_note = (
            "Hidden: your username, home paths, hostname, emails, phone numbers, "
            "public IP addresses, tokens, and other games' logs."
            if redact
            else "NOT hidden: redaction was turned off; check before sharing."
        )
        cap_mib = max_zip_bytes // (1024 * 1024) or 1
        dropped_note = (
            f"{dropped} oldest raw run(s) omitted to stay under {cap_mib} MiB.\n"
            if dropped
            else ""
        )
        if omitted:
            dropped_note += f"{omitted} oldest game log(s) omitted.\n"
        if shortened:
            dropped_note += "Files shortened to newest text: " + ", ".join(sorted(shortened)) + "\n"
        shown_scope = report.redact_for_share(scope) if redact and profile else scope
        game_part = "" if app_only else ", this game's run logs and game logs"
        readme = (
            f"Nadare diagnostic bundle\n"
            f"Created (UTC): {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
            f"Nadare version: {__version__} ({runlog.build_kind()})\n"
            f"Scope: {shown_scope}\n"
            f"Included: report.txt, timeline.txt, raw/nadare.log, system/stack logs"
            f"{game_part}.\n"
            f"{hidden_note}\n"
            f"{dropped_note}"
        )
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("README.txt", readme)
            for name, content in essential:
                if name == "report.txt" and dropped_note:
                    content = dropped_note + content
                zf.writestr(name, content)
            for _mtime, name, content in attachments:
                zf.writestr(name, content)
            for _mtime, name, content in extra_entries:
                zf.writestr(name, content)
        return buf.getvalue()

    zip_bytes = _build_bytes(kept_droppable, dropped_count)
    while len(zip_bytes) > max_zip_bytes and kept_droppable:
        kept_droppable.pop(0)
        dropped_count += 1
        zip_bytes = _build_bytes(kept_droppable, dropped_count)

    while len(zip_bytes) > max_zip_bytes and len(attachments) > 1:
        attachments.pop(0)
        omitted += 1
        zip_bytes = _build_bytes([], dropped_count)

    essential.extend((name, body) for _, name, body in attachments)
    attachments.clear()
    while len(zip_bytes) > max_zip_bytes:
        # Even essential files can exceed the budget. Keep their newest output,
        # measuring the complete archive (including the changing README) each time.
        i = max(range(len(essential)), key=lambda j: len(essential[j][1]))
        name, body = essential[i]
        if not body:
            raise ValueError("Diagnostic zip size limit is too small for its headers.")
        shortened.add(name)
        essential[i] = name, body[(len(body) + 1) // 2:]
        zip_bytes = _build_bytes([], dropped_count)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    tmp = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(zip_bytes)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return len(essential) + len(kept_droppable)


__all__ = [
    "BUNDLE_FILE_BYTES",
    "BUNDLE_HEAD_BYTES",
    "DIAGNOSTIC_ZIP_CAP_BYTES",
    "REDACT_OFF_HINT",
    "LogFile",
    "bundle",
    "diagnostic_bundle",
    "filter_lines",
    "list_logs",
    "read_head_and_tail",
    "read_tail",
    "read_tail_with_size",
    "redacted",
    "sessions",
    "trim_sessions",
]
