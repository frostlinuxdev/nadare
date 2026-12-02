# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811 - tests take the fixture imported below as an argument
"""An update of many changed files keeps a bounded number of sockets (audit 11-30 P04 F3).

Sophon stages one changed file at a time, each with a fresh thread pool. Each new thread dialled
its own connection and nothing handed it back, so a HoYo patch touching thousands of files held
thousands of idle TLS sockets until the end and could fail with "Too many open files".
"""

from __future__ import annotations

import pytest

pytest.importorskip("zstandard")

from test_sophon import Build, plan_for, servers  # noqa: E402,F401

from nadare.core import directdl as dd  # noqa: E402
from nadare.core import sophon  # noqa: E402

FILES = 30


def test_many_changed_files_reuse_a_few_connections(servers, tmp_path, monkeypatch):
    new = {}
    for i in range(FILES):
        old = bytes([i + 1]) * 200
        (tmp_path / f"f{i}.bin").write_bytes(old)
        new[f"f{i}.bin"] = old[:100] + b"\xee" * 100  # the second chunk changed
    build = Build(new, chunk_size=100)
    servers(build)
    peak = []
    real_pool = sophon.download_module.HttpClientPool

    class Counting(real_pool):
        def _connection(self, *a, **k):
            conn = super()._connection(*a, **k)
            peak.append(len(self._all))
            return conn

    monkeypatch.setattr(sophon.download_module, "HttpClientPool", Counting)
    dd.sync(plan_for(build, "2"), tmp_path, workers=2)
    assert all((tmp_path / name).read_bytes() == data for name, data in new.items())
    assert len(build.chunk_requests()) == FILES
    assert max(peak) <= 4, f"{max(peak)} connections open for {FILES} files"
