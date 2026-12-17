# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Where a game's logs live, and how old ones are pruned (issue #838).

``logs/<game-id>/<operation>-<YYYYMMDD-HHMMSS>.log`` is one run of one operation of one game;
``logs/<game-id>/background.log`` is the small rolling file for status/news/media checks. The
game id comes from the profile key, which is already unique per game copy (a second copy is
``<key>-2``), so every copy has its own folder.
"""

from __future__ import annotations

import contextvars
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from . import atomicfile, events, exitcode, paths, process

#: Runs kept per operation, and the most one game's folder may hold.
KEEP_RUNS = 5
GAME_CAP_BYTES = 50 * 1024 * 1024
#: Live soft cap for a single run log; steps, errors and [end] still record past it (#2504).
RUN_MAX_BYTES = 25 * 1024 * 1024
#: The rolling background file keeps about this much of its tail.
BACKGROUND_CAP_BYTES = 256 * 1024
#: Single-line cap before masking so a giant line stays fast and bounded (#2502).
LOG_LINE_CHARS = 4096
#: Progress lines are throttled to at most one every 30 s (plus 100%).
PROGRESS_LOG_INTERVAL = 30.0
#: Per-run cap on routine DXVK/VKD3D info lines (err:/warn: always kept, #1821).
LAYER_INFO_LINES = 20
PRESENTER_LINES = 8

BACKGROUND_FILE = "background.log"

_SAFE_ID = re.compile(r"[a-z0-9][a-z0-9._-]*")
_RUN_NAME = re.compile(
    r"(?P<operation>[a-z0-9_]+)-(?P<stamp>\d{8}-\d{6})(?:-(?P<n>[0-9a-f]{6}|\d+))?\.log"
)
_LAYER_INFO_RE = re.compile(r"^\s*(?:info:\s+|vkd3d:info:)", re.I)
_IMPORTANT_PREFIXES = ("[step]", "[error", "[warn", "error:", "[end]", "[status]", "[done]")


#: What :func:`game_id` makes of a key it has to clean: a slug, a dash and six hex digits.
_GENERATED_ID = re.compile(r".+-[0-9a-f]{6}")


def game_id(profile: str) -> str:
    """A folder name for ``profile`` that is safe on every filesystem.

    A key that is already lowercase and made of ``a-z 0-9 . _ -`` is its own id. Anything else
    (spaces, capitals, Unicode, a leading dot) becomes a lowercase slug plus a short hash of the
    exact key, so two keys that slug alike (or differ only by case, on a case-insensitive disk)
    never share a folder. A safe key that itself looks like such an id (``blue-archive-fc51ab``)
    gets a hash too, or it would share the folder of the key it looks generated from (#972).
    """
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:6]
    if _SAFE_ID.fullmatch(profile) and profile not in {".", ".."}:
        if not _GENERATED_ID.fullmatch(profile):
            return profile
        generated = f"{profile}-{digest}"
        # An older Nadare used the key itself as the folder name. Keep that folder until
        # the hashed one exists (or the old one is gone), so an existing profile's logs do
        # not move out from under it (#972 follow-up).
        logs = paths.logs_dir()
        if not (logs / generated).exists() and (logs / profile).is_dir():
            return profile
        return generated
    slug = re.sub(r"[^a-z0-9._-]+", "-", profile.lower()).strip(".-_")
    slug = slug[:40].strip(".-_") or "game"
    return f"{slug}-{digest}"


def run_log_path(logs: Path, profile: str, operation: str, now: datetime | None = None) -> Path:
    """``<logs>/<game-id>/<operation>-<stamp>.log`` for a new run, never an existing file."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    folder = logs / game_id(profile)
    base = _slug_operation(operation)
    path = folder / f"{base}-{stamp}.log"
    counter = 1
    while path.exists():
        counter += 1
        path = folder / f"{base}-{stamp}-{counter}.log"
    return path


def background_log_path(logs: Path, profile: str) -> Path:
    return logs / game_id(profile) / BACKGROUND_FILE


def _slug_operation(operation: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", operation.lower()).strip("_") or "run"


def operation_of(path: Path) -> str | None:
    """The operation a file in a game folder belongs to, ``"background"`` for the rolling file."""
    if path.name == BACKGROUND_FILE:
        return "background"
    key = _run_key(path)
    return key[0] if key else None


def run_order(path: Path) -> tuple[str, int]:
    """Sort key that puts a game folder's files in time order (same-second runs by counter)."""
    key = _run_key(path)
    return (key[1], key[2]) if key else ("", 0)


def _run_key(path: Path) -> tuple[str, str, int] | None:
    """``(operation, stamp, counter)`` for a file this module wrote, else ``None``."""
    match = _RUN_NAME.fullmatch(path.name)
    if match is None:
        return None
    raw = match["n"]
    counter = int(raw) if (raw and raw.isdigit()) else 1
    return match["operation"], match["stamp"], counter


def build_kind() -> str:
    """Which packaging is running: ``Flatpak``, ``AppImage`` or ``source`` (#2504)."""
    if os.environ.get("NADARE_FLATPAK") == "1" or Path("/.flatpak-info").exists():
        return "Flatpak"
    if os.environ.get("APPIMAGE"):
        return "AppImage"
    return "source"


def is_run_locked(path: Path | str) -> bool | None:
    """Probe advisory ``flock`` liveness on ``path`` (#2504).

    Returns ``True`` when a live writer holds ``LOCK_EX``, ``False`` when unlocked or
    absent, and ``None`` when the filesystem does not support ``flock``.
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
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return True
            if process.flock_unavailable(exc):
                return None
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def run_state(path: Path | str) -> str:
    """Classify a run log as ``running``, ``ok``, ``failed``, ``cancelled`` or ``interrupted``."""
    target = Path(path)
    locked = is_run_locked(target)
    if locked is True:
        return "running"
    try:
        with target.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return "interrupted"
    end_line = ""
    for line in reversed(tail.splitlines()):
        if "[end]" in line:
            end_line = line
            break
    if end_line:
        body = end_line.split("[end]", 1)[1].strip()
        if "outcome=ok" in body:
            return "ok"
        if "outcome=cancelled" in body or body.lower().startswith("cancelled"):
            return "cancelled"
        if "outcome=failed" in body or body.lower().startswith("failed:"):
            return "failed"
        m_exit = re.search(r"\bexit=(-?\d+)\b", body)
        if m_exit:
            return "ok" if int(m_exit.group(1)) == 0 else "failed"
        return "ok"
    if locked is None:
        try:
            if time.time() - target.stat().st_mtime <= 120.0:
                return "running"
        except OSError:
            pass
    return "interrupted"


def prune_game(
    folder: Path,
    *,
    keep: int = KEEP_RUNS,
    max_bytes: int = GAME_CAP_BYTES,
    protect: Iterable[Path] = (),
) -> list[Path]:
    """Delete old runs in one game's folder; return what was removed.

    Keeps the newest ``keep`` runs of each operation, then removes the oldest remaining runs
    until the folder fits ``max_bytes``. The newest run overall, any path in ``protect`` (a run
    still being written) and files this module did not write are never removed.
    """
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []
    protected = {Path(p) for p in protect}
    by_operation: dict[str, list[tuple[tuple[str, int], Path]]] = {}
    for path in entries:
        key = _run_key(path)
        if key is not None and path.is_file():
            if is_run_locked(path) is True:
                protected.add(path)
            by_operation.setdefault(key[0], []).append(((key[1], key[2]), path))

    removed: list[Path] = []
    survivors: list[tuple[tuple[str, int], Path]] = []
    everything = [item for runs in by_operation.values() for item in runs]
    newest = {max(everything, key=lambda item: item[0])[1]} if everything else set()
    for runs in by_operation.values():
        runs.sort(key=lambda item: item[0], reverse=True)  # newest first
        for index, (order, path) in enumerate(runs):
            if index >= keep and path not in protected and _remove(path):
                removed.append(path)
            else:
                survivors.append((order, path))

    def size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    total = sum(size(path) for path in entries if path.is_file())
    for _order, path in sorted(survivors, key=lambda item: item[0]):  # oldest first
        if total <= max_bytes:
            break
        if path in newest or path in protected:
            continue
        freed = size(path)
        if _remove(path):
            removed.append(path)
            total -= freed
    return removed


def _remove(path: Path) -> bool:
    try:
        path.unlink()
    except OSError:
        return False
    return True


def trim_rolling(path: Path, max_bytes: int = BACKGROUND_CAP_BYTES) -> bool:
    """Cut a rolling file to its last ``max_bytes`` bytes, starting on a whole line."""
    try:
        size = path.stat().st_size
        if size <= max_bytes:
            return False
        with open(path, "rb") as handle:
            handle.seek(size - max_bytes)
            tail = handle.read()
    except OSError:
        return False
    newline = tail.find(b"\n")
    tail = tail[newline + 1 :] if newline != -1 else b""
    temp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(tail)
        os.replace(temp, path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass
        return False
    return True


def mask_log_line(line: str, *, heuristic: bool = True) -> str:
    """Mask a log line, cutting to :data:`LOG_LINE_CHARS` first (#2502).

    The cut is at a whitespace boundary and a token that crosses the limit is dropped
    whole: a secret cut short could fall under the masking length and show in part.
    Set ``heuristic=False`` for filesystem path lines so long folder names stay intact
    while named secrets, JWTs and URL credentials are still redacted.
    """
    masker = events.mask if heuristic else events.mask_known
    if len(line) <= LOG_LINE_CHARS:
        return masker(line)
    head = line[:LOG_LINE_CHARS]
    if not line[LOG_LINE_CHARS].isspace():
        parts = head.rsplit(None, 1)
        head = parts[0] if len(parts) == 2 else ""
    return f"{masker(head)} …<{len(line) - len(head)} chars cut>"


def _is_important_line(line: str) -> bool:
    stripped = line.lstrip()
    low = stripped.lower()
    return any(low.startswith(prefix) for prefix in _IMPORTANT_PREFIXES)


class RunLog:
    """Shared per-run log writer for GUI workers, CLI commands and move logs (#2504).

    Holds a non-blocking exclusive ``flock`` on the run file while open so readers can tell
    a live run from an interrupted one without guessing. Enforces a live byte cap that keeps
    ``[step]``, errors, warnings and ``[end]`` even during a noisy crash loop.
    """

    def __init__(
        self,
        profile: str,
        operation: str,
        *,
        logs_dir: Path | None = None,
        rolling: bool = False,
        max_bytes: int = RUN_MAX_BYTES,
        now: datetime | None = None,
        run_id: str | None = None,
        header_label: str | None = None,
    ) -> None:
        self.profile = profile
        self.operation = operation
        self.rolling = rolling
        self.run_id = run_id or secrets.token_hex(3)
        self.path: Path | None = None
        self.started_utc: datetime | None = None
        self.started_monotonic: float = 0.0
        self._logs_dir = logs_dir
        self._max_bytes = max(1, int(max_bytes))
        self._now = now
        self._header_label = header_label
        self._stream: TextIO | None = None
        self._lock = threading.Lock()
        self._bytes_written = 0
        self._capped = False
        self._ended = False
        self._last_progress_logged = -PROGRESS_LOG_INTERVAL
        self._layer_info_kept = 0
        self._presenter_lines_kept = 0
        self._ctx_token: contextvars.Token[RunContext | None] | None = None
        self._ctx: RunContext | None = None

    def open(self) -> RunLog:
        """Create/open the log file, lock it, and write the UTC header."""
        with self._lock:
            if self._stream is not None:
                return self
            from .. import __version__

            logs = self._logs_dir if self._logs_dir is not None else paths.logs_dir()
            logs.mkdir(parents=True, exist_ok=True)
            stamp = self._now or datetime.now(UTC)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            else:
                stamp = stamp.astimezone(UTC)
            self.started_utc = stamp

            if self.rolling:
                path = background_log_path(logs, self.profile)
            else:
                path = run_log_path(logs, self.profile, self.operation, now=stamp)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.rolling:
                trim_rolling(path)

            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            if not self.rolling:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if not process.flock_unavailable(exc):
                        pass
            self._stream = os.fdopen(fd, "a", encoding="utf-8")
            self.path = path
            self.started_monotonic = time.monotonic()

            label = mask_log_line(self._header_label or self.profile)
            first_ts = stamp.strftime("%Y-%m-%dT%H:%M:%S")
            iso_utc = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
            leading = "\n" if (self.rolling and path.stat().st_size > 0) else ""
            first_line = (
                f"{leading}===== {first_ts} {self.operation} ({label}) | nadare {__version__} ====="
            )
            header = (
                f"{first_line}\n"
                f"run_id: {self.run_id}\n"
                f"started: {iso_utc}\n"
                f"pid: {os.getpid()}\n"
                f"build: {build_kind()}\n"
            )
            self._raw_write_locked(header)
            if not self.rolling:
                self._ctx = RunContext(
                    profile=self.profile,
                    game_id=game_id(self.profile),
                    operation=self.operation,
                    run_id=self.run_id,
                    writer=self,
                )
                self._ctx_token = _CURRENT_RUN.set(self._ctx)
                try:
                    prune_game(path.parent, protect=[path])
                except Exception:  # noqa: BLE001 - pruning is best effort
                    pass
            return self

    def _raw_write_locked(self, text: str) -> None:
        if self._stream is None:
            return
        try:
            self._stream.write(text)
            self._stream.flush()
            self._bytes_written += len(text.encode("utf-8", errors="replace"))
        except OSError:
            pass

    def write(self, text: str) -> None:
        """Compatibility write helper (writes raw masked text with no extra prefix)."""
        with self._lock:
            self._raw_write_locked(text)

    def flush(self) -> None:
        with self._lock:
            if self._stream is not None:
                try:
                    self._stream.flush()
                except OSError:
                    pass

    def write_line(
        self,
        line: str,
        *,
        important: bool = False,
        heuristic: bool = True,
    ) -> None:
        """Write one (possibly multi-line) entry with monotonic offset, masking and live cap."""
        with self._lock:
            if self._stream is None:
                return
            cleaned = line.rstrip("\n")
            is_imp = important or _is_important_line(cleaned)
            if not is_imp and self._bytes_written >= self._max_bytes:
                if not self._capped:
                    self._capped = True
                    mib = max(1, self._max_bytes // (1024 * 1024))
                    prefix = f"+{time.monotonic() - self.started_monotonic:6.1f}s "
                    notice = (
                        f"{prefix}[warn/runlog] run log reached {mib} MiB; suppressing further "
                        "game output (steps, errors and [end] are still recorded)\n"
                    )
                    self._raw_write_locked(notice)
                return
            masked = mask_log_line(cleaned, heuristic=heuristic)
            prefix = f"+{time.monotonic() - self.started_monotonic:6.1f}s "
            formatted = "\n".join(prefix + part for part in masked.split("\n")) + "\n"
            self._raw_write_locked(formatted)

    def _drop_layer_info(self, line: str) -> bool:
        if not _LAYER_INFO_RE.match(line):
            return False
        from . import launch_window

        if launch_window.is_first_frame(line):
            if self._presenter_lines_kept < PRESENTER_LINES:
                self._presenter_lines_kept += 1
                return False
            return True
        if self._layer_info_kept < LAYER_INFO_LINES:
            self._layer_info_kept += 1
            return False
        return True

    def write_event(self, event: events.Event) -> None:
        """Write a backend :class:`Event`, applying progress and DXVK info throttling."""
        if event.kind == "window_seen":
            return
        if event.kind == "progress":
            now = time.monotonic()
            done = event.progress is not None and event.progress >= 1.0
            if not done and now - self._last_progress_logged < PROGRESS_LOG_INTERVAL:
                return
            self._last_progress_logged = now
        elif event.kind == "log" and self._drop_layer_info(event.message):
            return
        important = event.kind in {"step", "error", "warn", "status", "done"}
        self.write_line(f"[{event.kind}] {event.message}", important=important)

    def finish(
        self,
        outcome: str = "ok",
        *,
        exit_code: int | None = None,
        signal_name: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Write the structured ``[end]`` line once (#2504)."""
        with self._lock:
            if self._stream is None or self._ended:
                return
            self._ended = True
            elapsed = exitcode.short_duration(time.monotonic() - self.started_monotonic)
            parts = [f"outcome={outcome}"]
            if exit_code is not None:
                parts.append(f"exit={int(exit_code)}")
            if signal_name:
                parts.append(f"signal={signal_name}")
            parts.append(f"duration={elapsed}")
            parts.append(f"after {elapsed}")
            if reason:
                clean_reason = mask_log_line(" ".join(str(reason).split()))
                parts.append(f"reason={clean_reason}")
            line = "[end] " + " ".join(parts)
            prefix = f"+{time.monotonic() - self.started_monotonic:6.1f}s "
            self._raw_write_locked(prefix + line + "\n")

    def close(self) -> None:
        """Close the log file, release its ``flock``, and unbind its run context."""
        with self._lock:
            stream = self._stream
            self._stream = None
            token = self._ctx_token
            ctx = self._ctx
            self._ctx_token = None
            self._ctx = None
        if token is not None:
            try:
                _CURRENT_RUN.reset(token)
            except ValueError:
                if _CURRENT_RUN.get() is ctx:
                    _CURRENT_RUN.set(None)
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass

    def __enter__(self) -> RunLog:
        return self.open()

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()


@dataclass(frozen=True)
class RunContext:
    """Active per-game run bound in :mod:`contextvars` for log mirroring (#2505)."""

    profile: str
    game_id: str
    operation: str
    run_id: str
    writer: RunLog


_CURRENT_RUN: contextvars.ContextVar[RunContext | None] = contextvars.ContextVar(
    "nadare_run_context", default=None
)


def current_run() -> RunContext | None:
    """Return the active :class:`RunContext` in this thread/context, or ``None``."""
    return _CURRENT_RUN.get()


def bind_run(rl: RunLog) -> contextvars.Token[RunContext | None]:
    """Bind ``rl`` as the active run context in the current thread/context."""
    ctx = RunContext(
        profile=rl.profile,
        game_id=game_id(rl.profile),
        operation=rl.operation,
        run_id=rl.run_id,
        writer=rl,
    )
    return _CURRENT_RUN.set(ctx)


def reset_run(token: contextvars.Token[RunContext | None]) -> None:
    """Restore the previous run context."""
    try:
        _CURRENT_RUN.reset(token)
    except ValueError:
        _CURRENT_RUN.set(None)


def submit(
    executor: ThreadPoolExecutor,
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Future[Any]:
    """Submit ``fn`` to ``executor`` while propagating the active :class:`RunContext` (#2505)."""
    ctx = contextvars.copy_context()
    return executor.submit(ctx.run, fn, *args, **kwargs)


class ContextThreadPoolExecutor(ThreadPoolExecutor):
    """A :class:`ThreadPoolExecutor` that copies the caller's ``contextvars`` into every task."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        ctx = contextvars.copy_context()
        return super().submit(ctx.run, fn, *args, **kwargs)


def spawn_thread(
    target: Callable[..., Any],
    *args: Any,
    name: str | None = None,
    daemon: bool = True,
    **kwargs: Any,
) -> threading.Thread:
    """Create a :class:`threading.Thread` that inherits the caller's ``contextvars`` (#2505)."""
    ctx = contextvars.copy_context()
    return threading.Thread(
        target=ctx.run,
        args=(target, *args),
        kwargs=kwargs,
        name=name,
        daemon=daemon,
    )


#: Marker file tracking which interrupted runs have already been noticed (#2511).
_INTERRUPTED_SEEN_FILE = ".interrupted-seen.json"


@dataclass(frozen=True)
class InterruptedRun:
    """One game's most recent run that ended without an ``[end]`` line (#2511)."""

    profile: str
    operation: str
    path: Path


def _read_seen_interrupted(marker: Path) -> dict[str, str]:
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
    except (OSError, ValueError):
        pass
    return {}


def unseen_interrupted_runs(
    profiles: Iterable[str],
    *,
    logs_dir: Path | None = None,
    state_file: Path | None = None,
) -> list[InterruptedRun]:
    """Return profiles whose latest run was interrupted and not yet noticed (#2511)."""
    root = Path(logs_dir) if logs_dir is not None else paths.logs_dir()
    marker = Path(state_file) if state_file is not None else (root / _INTERRUPTED_SEEN_FILE)
    seen = _read_seen_interrupted(marker)
    found: list[InterruptedRun] = []
    for profile in profiles:
        gid = game_id(profile)
        folder = root / gid
        if not folder.is_dir():
            continue
        runs: list[tuple[tuple[str, int], str, Path]] = []
        try:
            for entry in folder.iterdir():
                if not entry.is_file():
                    continue
                key = _run_key(entry)
                if key is None:
                    continue
                runs.append(((key[1], key[2]), key[0], entry))
        except OSError:
            continue
        if not runs:
            continue
        _order, op, newest = max(runs, key=lambda item: item[0])
        if seen.get(gid) == newest.name:
            continue
        if run_state(newest) == "interrupted" and _has_run_header(newest):
            found.append(InterruptedRun(profile=profile, operation=op, path=newest))
    return found


def _has_run_header(path: Path) -> bool:
    """Whether ``path`` came from the #2504 writer, which always ends a run with ``[end]``.

    Older versions (b40 and before) did not always write ``[end]`` (a Steam hand-off never did),
    so a missing end line in their logs says nothing about how the run ended."""
    try:
        with path.open("rb") as handle:
            head = handle.read(1024).decode("utf-8", errors="replace")
    except OSError:
        return False
    return any(line.startswith("run_id: ") for line in head.splitlines()[:8])


def mark_interrupted_seen(
    runs: Iterable[InterruptedRun],
    *,
    logs_dir: Path | None = None,
    state_file: Path | None = None,
) -> None:
    """Record ``runs`` as noticed so the startup prompt is shown only once (#2511)."""
    items = list(runs)
    if not items:
        return
    root = Path(logs_dir) if logs_dir is not None else paths.logs_dir()
    marker = Path(state_file) if state_file is not None else (root / _INTERRUPTED_SEEN_FILE)
    seen = _read_seen_interrupted(marker)
    for item in items:
        seen[game_id(item.profile)] = item.path.name
    try:
        atomicfile.write(
            marker,
            json.dumps(seen, indent=2, sort_keys=True) + "\n",
            mode=0o600,
            make_parent=True,
        )
    except OSError:
        pass


__all__ = [
    "BACKGROUND_CAP_BYTES",
    "BACKGROUND_FILE",
    "GAME_CAP_BYTES",
    "KEEP_RUNS",
    "LAYER_INFO_LINES",
    "LOG_LINE_CHARS",
    "PRESENTER_LINES",
    "PROGRESS_LOG_INTERVAL",
    "RUN_MAX_BYTES",
    "ContextThreadPoolExecutor",
    "InterruptedRun",
    "RunContext",
    "RunLog",
    "background_log_path",
    "bind_run",
    "build_kind",
    "current_run",
    "game_id",
    "is_run_locked",
    "mark_interrupted_seen",
    "mask_log_line",
    "operation_of",
    "prune_game",
    "reset_run",
    "run_log_path",
    "run_order",
    "run_state",
    "spawn_thread",
    "submit",
    "trim_rolling",
    "unseen_interrupted_runs",
]
