# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Connection monitor for the download queue (#1949).

While downloads run, checks reachability of the active download host every 5 s
without contacting any extra external endpoint. After 3 consecutive failures it
signals the queue to pause running jobs ("paused: offline"), and once
reachability returns it signals the queue to resume only the jobs it paused.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Callable
from typing import Literal
from urllib.parse import urlsplit

from .download import proxy_url

#: Seconds between reachability checks while downloads are active (#1949).
CHECK_INTERVAL_S = 5.0
#: Consecutive probe failures required before pausing the queue (#1949).
FAILURE_THRESHOLD = 3
#: Timeout for a single TCP reachability probe.
PROBE_TIMEOUT_S = 3.0

MonitorAction = Literal["pause", "resume", "ok", "degraded"]


def probe_host(host: str, port: int = 443, timeout: float = PROBE_TIMEOUT_S) -> bool:
    """Cheap TCP reachability check against an active download host (#1949)."""
    if not host:
        return False
    address = _proxy_for(host, port) or (host, port)
    try:
        with socket.create_connection(address, timeout=timeout):
            return True
    except OSError:
        return False


def _proxy_for(host: str, port: int) -> tuple[str, int] | None:
    """The proxy downloads from ``host``/``port`` go through, if any.

    Behind a proxy the download host is often not reachable directly, so probing it would
    pause every download and never resume; the proxy is what has to be reachable (#1949).
    Which proxy that is, is the download code's rule: probing one it does not use would pause
    downloads that work.
    """
    url = proxy_url("http" if port == 80 else "https", host)
    if not url:
        return None
    try:
        parts = urlsplit(url if "://" in url else "http://" + url)
        if not parts.hostname:
            return None
        return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None


class ConnectionMonitor:
    """State machine for download-queue connection loss and recovery (#1949).

    Pure clock- and probe-driven logic so tests can inject a fake clock and
    fake probe without real sockets or sleeps.
    """

    def __init__(
        self,
        *,
        probe: Callable[[str, int], bool] = probe_host,
        clock: Callable[[], float] = time.monotonic,
        interval_s: float = CHECK_INTERVAL_S,
        failure_threshold: int = FAILURE_THRESHOLD,
    ) -> None:
        self._probe = probe
        self._clock = clock
        self.interval_s = float(interval_s)
        self.failure_threshold = max(1, int(failure_threshold))
        self._active = False
        self._offline = False
        self._consecutive_failures = 0
        self._last_check_at: float | None = None

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_offline(self) -> bool:
        return self._offline

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def start(self) -> None:
        """Begin monitoring; the first probe is due after ``interval_s``."""
        if not self._active:
            self._active = True
            self._last_check_at = self._clock()

    def stop(self) -> None:
        """Stop monitoring and reset failure/offline state."""
        self._active = False
        self._offline = False
        self._consecutive_failures = 0
        self._last_check_at = None

    def due(self) -> bool:
        """Whether enough time has elapsed since the last check."""
        if not self._active:
            return False
        if self._last_check_at is None:
            return True
        return (self._clock() - self._last_check_at) >= self.interval_s

    def mark_checked(self) -> None:
        """Record that a check was started at the current clock time."""
        self._last_check_at = self._clock()

    def run_probe(self, host: str, port: int = 443) -> bool:
        """Run the configured probe safely, treating OSError as unreachable."""
        if not host:
            return False
        try:
            return bool(self._probe(host, port))
        except OSError:
            return False

    def record_result(self, reachable: bool) -> MonitorAction:
        """Update state from one probe outcome and return the resulting action."""
        if reachable:
            self._consecutive_failures = 0
            if self._offline:
                self._offline = False
                return "resume"
            return "ok"
        self._consecutive_failures += 1
        if not self._offline and self._consecutive_failures >= self.failure_threshold:
            self._offline = True
            return "pause"
        return "degraded"

    def step(self, host: str | None, port: int = 443) -> MonitorAction | None:
        """Run one synchronous check if due; returns ``None`` if not due or no host."""
        if not self._active or not host or not self.due():
            return None
        self.mark_checked()
        return self.record_result(self.run_probe(host, port))
