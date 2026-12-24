# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A download under a speed limit sleeps while it waits, and still reaches the limit (#2680)."""

from __future__ import annotations

import threading
import time

import pytest

from nadare.core.transfer import TokenBucket


@pytest.mark.parametrize("shared", [True, False])
def test_waiting_connections_do_not_spin(tmp_path, monkeypatch, shared):
    """Many connections share one limit: each looks at the budget a few times per second."""
    bucket = TokenBucket()
    if shared:
        bucket.attach(tmp_path / "budget")
    bucket.set_limit(20)
    waits = []
    real = bucket._condition.wait
    monkeypatch.setattr(
        bucket._condition, "wait", lambda timeout=None: (waits.append(timeout), real(timeout))[1]
    )
    connections, blocks, block = 8, 10, 65536

    def read():
        for _ in range(blocks):
            bucket.take(block)

    threads = [threading.Thread(target=read) for _ in range(connections)]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    seconds = time.monotonic() - started

    total = connections * blocks * block
    assert waits, "the limit was never reached, so this checked nothing"
    assert min(waits) >= 0.02
    # The burst is a tenth of a second of traffic; the rest has to come at the limit.
    assert seconds >= total / 20e6 - 0.11
