# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""File logging with rotation and secret masking.

Everything under Nadare logs to ``core.paths.logs_dir()/nadare.log``. A filter
runs :func:`core.events.mask` over every record before it is formatted, so a
token that sneaks into a message or argument is reduced to ``first4…last4`` and
never written verbatim. Console output is opt-in (the CLI prints Events itself).
"""

from __future__ import annotations

import contextlib
import faulthandler
import fcntl
import logging
import logging.handlers
import os
import signal
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import paths, runlog
from .events import _REDACTED, is_secret_key, mask, mask_emails, mask_traceback

LOGGER_NAME = "nadare"
DEFAULT_FILE = "nadare.log"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 5

_lock = threading.Lock()
_configured = False

STACKS_FILE = "nadare-stacks.log"
#: Cap the SIGUSR1 stack dump file at 1 MiB, keeping one ``.1`` backup (#2502).
STACKS_MAX_BYTES = 1024 * 1024
#: faulthandler writes to a file descriptor, so the file must stay open for the process's life.
_stack_dump_file: Any = None


class _RotatingFileHandler(logging.handlers.RotatingFileHandler):
    """A rotating handler that creates its directory when first opened.

    :func:`setup` deliberately does not touch the filesystem; the directory is
    only created when the first record is emitted. With ``delay=True`` this
    means importing a module never creates ``$XDG_STATE_HOME`` — important so
    tests can redirect it after import and never write to the real state dir.
    """

    def _open(self):
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        stream = super()._open()
        # Logs carry paths and any secret that outran the masker; keep them
        # private like ``secrets.json`` rather than relying on the process umask.
        with contextlib.suppress(OSError):
            os.chmod(self.baseFilename, 0o600)
        return stream

    _lock_fd: int | None = None

    def _cross_process_lock(self) -> int | None:
        """A private ``<log>.lock`` beside the log; ``None`` where it cannot be had."""
        if self._lock_fd is None:
            try:
                Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
                self._lock_fd = os.open(
                    self.baseFilename + ".lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600
                )
            except OSError:
                return None
        return self._lock_fd

    def _reopen_if_rotated(self) -> None:
        """Another process rotated the log: write to the new file, not the renamed one."""
        if self.stream is None:
            return
        try:
            current = os.stat(self.baseFilename)
            mine = os.fstat(self.stream.fileno())
        except OSError:
            current = None
            mine = None
        if current is None or (current.st_dev, current.st_ino) != (mine.st_dev, mine.st_ino):
            with contextlib.suppress(Exception):
                self.stream.close()
            self.stream = self._open()

    def emit(self, record: logging.LogRecord) -> None:
        """Write (and rotate) under a lock every Nadare process shares (#622).

        The stdlib only locks within one process: a GUI and a CLI rotating the same log
        renamed the backups twice and lost lines."""
        fd = self._cross_process_lock()
        if fd is None:
            super().emit(record)
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:  # no flock on this filesystem: the old in-process behaviour
            super().emit(record)
            return
        try:
            self._reopen_if_rotated()
            super().emit(record)
            if self.stream is not None:
                with contextlib.suppress(Exception):
                    self.stream.flush()
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._lock_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(self._lock_fd)
                self._lock_fd = None

    def handleError(self, record: logging.LogRecord) -> None:
        # The default prints a full "--- Logging error ---" traceback for every
        # record when the state dir is read-only or full. Switch to stderr once
        # instead, and leave ``_configured`` unset so a later setup can retry.
        with contextlib.suppress(Exception):
            self.close()
        _switch_to_fallback(self, record)


def _parent_writable(path: Path) -> bool:
    """Best-effort check before handing the path to a delayed file handler."""
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if path.exists() and not os.access(path, os.W_OK):
        return False
    return os.access(parent, os.W_OK)


class MaskingFilter(logging.Filter):
    """Mask secret-looking values in the message and its arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        # This record contains variable names only. The generic token heuristic
        # would shorten long names and make the launch diagnostic unreadable.
        if record.name == "nadare.core.launchenv" and hasattr(record, "dropped_env_names"):
            record.msg = "Launch environment dropped names: " + ", ".join(record.dropped_env_names)
            record.args = ()
            return True
        # Tracebacks are formatted at emit time, after this filter runs, so a
        # secret in an exception message would otherwise reach the file intact.
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = mask_emails(mask_traceback(record.exc_text))
        if record.stack_info:
            record.stack_info = mask_emails(mask_traceback(record.stack_info))
        if not isinstance(record.msg, str):
            # ``log.error(exc)``: the message is formatted with str() anyway; mask that (#2232).
            record.msg = str(record.msg)
        if isinstance(record.msg, str) and not isinstance(record.args, dict):
            try:
                record.msg = mask_emails(mask(record.getMessage()))
                record.args = ()
                return True
            except Exception:  # noqa: BLE001 - bad format: mask pieces separately
                pass
        if isinstance(record.msg, str):
            record.msg = mask_emails(mask(record.msg))
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: (
                        _REDACTED
                        if is_secret_key(k)
                        else _mask_arg(v)
                    )
                    for k, v in record.args.items()
                }
            else:
                record.args = tuple(
                    mask_emails(mask(a)) if isinstance(a, str) else a for a in record.args
                )
        return True


def _mask_arg(value: Any) -> Any:
    """A dict arg masked: numbers and None stay as they are for ``%d``/``%f`` (#2232)."""
    if value is None or isinstance(value, (int, float)):
        return value
    return mask_emails(mask(value if isinstance(value, str) else str(value)))


class _UTCFormatter(logging.Formatter):
    """Format ``nadare.log`` timestamps in UTC ISO-8601 ms and include ``run_tag`` (#2505)."""

    converter = time.gmtime

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{int(record.msecs):03d}Z"

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, "run_tag"):
            record.run_tag = ""
        return super().format(record)


class RunTagFilter(logging.Filter):
    """Attach ``[game/op#run_id]`` (or ``[game]`` out-of-run) to log records (#2505)."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = runlog.current_run()
        if ctx is not None:
            record.run_tag = f"[{ctx.game_id}/{ctx.operation}#{ctx.run_id}] "
        else:
            profile = getattr(record, "profile", None)
            if profile:
                record.run_tag = f"[{runlog.game_id(str(profile))}] "
            else:
                record.run_tag = ""
        return True


_mirror_guard = threading.local()


class RunMirrorHandler(logging.Handler):
    """Mirror ``INFO+`` (or ``DEBUG+`` when verbose) records into the active run log (#2505)."""

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(_mirror_guard, "active", False):
            return
        ctx = runlog.current_run()
        if ctx is None or ctx.writer.rolling:
            return
        root_level = logging.getLogger(LOGGER_NAME).level
        min_level = logging.DEBUG if root_level <= logging.DEBUG else logging.INFO
        if record.levelno < min_level:
            return
        _mirror_guard.active = True
        try:
            short_mod = record.name.rsplit(".", 1)[-1] or "nadare"
            if record.levelno >= logging.ERROR:
                lvl = "error"
            elif record.levelno >= logging.WARNING:
                lvl = "warn"
            elif record.levelno >= logging.INFO:
                lvl = "info"
            else:
                lvl = "debug"
            msg = record.getMessage()
            ctx.writer.write_line(
                f"[{lvl}/{short_mod}] {msg}",
                important=record.levelno >= logging.WARNING,
            )
        except Exception:  # noqa: BLE001 - mirroring must never break logging
            pass
        finally:
            _mirror_guard.active = False


def _fallback_handler(
    logger: logging.Logger,
    formatter: logging.Formatter | None,
    filters: list[logging.Filter],
) -> logging.Handler:
    """Return the logger's stderr fallback handler, adding it once if needed."""
    for handler in logger.handlers:
        if getattr(handler, "_nadare_fallback", False):
            return handler
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, logging.FileHandler
        ):
            return handler
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    for masking in filters:
        stream.addFilter(masking)
    stream._nadare_fallback = True  # type: ignore[attr-defined]
    logger.addHandler(stream)
    return stream


def _remove_fallback(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        if getattr(handler, "_nadare_fallback", False):
            logger.removeHandler(handler)
            handler.close()


def _switch_to_fallback(broken: _RotatingFileHandler, record: logging.LogRecord) -> None:
    """Drop a failed file handler and emit this record to stderr instead."""
    global _configured
    logger = logging.getLogger(LOGGER_NAME)
    with _lock:
        for handler in list(logger.handlers):
            if handler is broken or isinstance(handler, logging.FileHandler):
                logger.removeHandler(handler)
        stream = _fallback_handler(logger, broken.formatter, list(broken.filters))
        _configured = False
    stream.handle(record)


def setup(
    level: int | str | None = None,
    *,
    filename: str | Path | None = None,
    console: bool = False,
    max_bytes: int = MAX_BYTES,
    backup_count: int = BACKUP_COUNT,
) -> logging.Logger:
    """Configure the ``nadare`` root logger once; safe to call repeatedly.

    A later call that names a ``level`` still applies it (``-v`` runs after the
    import-time setup), but never reattaches handlers.
    """
    global _configured
    logger = logging.getLogger(LOGGER_NAME)
    with _lock:
        if _configured:
            if level is not None:
                logger.setLevel(level if isinstance(level, int) else logging.getLevelName(level))
            return logger
        if level is None:
            level = logging.INFO
        logger.setLevel(level if isinstance(level, int) else logging.getLevelName(level))
        logger.propagate = False

        path = Path(filename) if filename else (paths.logs_dir() / DEFAULT_FILE)

        formatter = _UTCFormatter("%(asctime)s %(levelname)-7s %(name)s: %(run_tag)s%(message)s")
        masking = MaskingFilter()
        tagger = RunTagFilter()
        mirror = RunMirrorHandler()
        mirror.addFilter(masking)

        attached = False
        file_ok = False
        try:
            if not _parent_writable(path):
                raise OSError(f"log folder is not writable: {path.parent}")
            file_handler = _RotatingFileHandler(
                path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
                delay=True,
            )
            file_handler.setFormatter(formatter)
            file_handler.addFilter(masking)
            file_handler.addFilter(tagger)
            logger.addHandler(file_handler)
            file_ok = True
        except OSError:
            # A read-only state dir must not take the launcher down; a stderr
            # fallback below keeps the record visible without a traceback.
            pass

        if file_ok:
            _remove_fallback(logger)
            attached = True
        elif not console:
            _fallback_handler(logger, formatter, [masking, tagger])

        if console:
            _remove_fallback(logger)
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(formatter)
            stream_handler.addFilter(masking)
            stream_handler.addFilter(tagger)
            logger.addHandler(stream_handler)
            attached = True

        # Without a writable log file every call gets here again: replace the mirror, or each
        # one more would write every line into the run log once more.
        for handler in list(logger.handlers):
            if isinstance(handler, RunMirrorHandler):
                logger.removeHandler(handler)
        logger.addHandler(mirror)
        _configured = attached
    return logger


def reset() -> None:
    """Remove and close the ``nadare`` handlers, allowing a fresh :func:`setup`.

    Used by the test suite to re-point the file handler at a per-test tmp dir;
    production code never needs it.
    """
    global _configured
    logger = logging.getLogger(LOGGER_NAME)
    with _lock:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001 - closing must never raise
                pass
        _configured = False


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a child logger, configuring the root on first use."""
    setup()
    if not name or name == LOGGER_NAME:
        return logging.getLogger(LOGGER_NAME)
    return logging.getLogger(
        name if name.startswith(LOGGER_NAME + ".") else f"{LOGGER_NAME}.{name}"
    )


def log_path() -> Path:
    """The configured log file, or the default location when not yet set up."""
    logger = logging.getLogger(LOGGER_NAME)
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler):
            return Path(handler.baseFilename)
    return paths.logs_dir() / DEFAULT_FILE


def _rotate_stacks_log(target: Path, max_bytes: int = STACKS_MAX_BYTES) -> None:
    """Rotate ``nadare-stacks.log`` to ``.1`` once it reaches ``max_bytes`` (#2502)."""
    try:
        size = target.stat().st_size
    except OSError:
        return
    if size < max_bytes:
        return
    backup = target.with_name(target.name + ".1")
    with contextlib.suppress(OSError):
        os.replace(target, backup)
        with contextlib.suppress(OSError):
            os.chmod(backup, 0o600)


def install_stack_dump(
    path: str | Path | None = None, *, max_bytes: int = STACKS_MAX_BYTES
) -> Path | None:
    """Make ``kill -USR1 <pid>`` write every thread's stack to ``nadare-stacks.log``.

    A stuck window cannot be inspected without a debugger (ptrace is often blocked), so the
    process dumps its own threads on request. Returns the file, or ``None`` when the platform
    has no SIGUSR1, when called off the main thread, or when the file cannot be opened: this is
    a diagnostic and never stops startup.
    """
    global _stack_dump_file
    sigusr1 = getattr(signal, "SIGUSR1", None)
    if sigusr1 is None or threading.current_thread() is not threading.main_thread():
        return None
    target = Path(path) if path else paths.logs_dir() / STACKS_FILE
    stream = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _rotate_stacks_log(target, max_bytes=max_bytes)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        stream = os.fdopen(fd, "a", encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(target, 0o600)
        faulthandler.register(sigusr1, file=stream, all_threads=True)
    except (OSError, RuntimeError, ValueError):
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()
        return None
    if _stack_dump_file is not None:
        with contextlib.suppress(Exception):
            _stack_dump_file.close()
    _stack_dump_file = stream
    return target
