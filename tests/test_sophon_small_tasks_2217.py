# SPDX-License-Identifier: GPL-3.0-or-later
"""A small Sophon package keeps every worker busy (#2217).

Each task used to take up to 32 chunks of one file, so a package of a few hundred chunks
(most ZZZ content and voice packages) gave a handful of tasks: most workers sat idle while a
few long tasks finished one chunk after another. The batch is now sized from the package:
small packages get one chunk per task, while a package with chunks enough for every worker
keeps the 32-chunk batches (fewer opens and futures). All builds are fake and served from
localhost.
"""

from __future__ import annotations

import threading
import time

from test_sophon import Build, servers  # noqa: F401 - fixture reuse

from nadare.core import sophon


def test_the_batch_is_sized_from_the_package():
    assert sophon._chunks_per_task(1, 24) == 1
    assert sophon._chunks_per_task(300, 24) == 3
    assert sophon._chunks_per_task(60_000, 24) == sophon._CHUNKS_PER_TASK
    assert sophon._chunks_per_task(0, 0) == 1


def test_a_one_file_package_spreads_over_the_workers(servers, monkeypatch, tmp_path):  # noqa: F811
    data = bytes(range(256)) * 25  # 6,400 bytes: 64 chunks of 100, all different
    build = Build({"pack/one.blk": data})
    servers(build)
    real = sophon._fetch_chunk_cached
    lock = threading.Lock()
    busy = [0, 0]  # now, most at once

    def slow_fetch(*args, **kwargs):
        with lock:
            busy[0] += 1
            busy[1] = max(busy[1], busy[0])
        try:
            time.sleep(0.02)
            return real(*args, **kwargs)
        finally:
            with lock:
                busy[0] -= 1

    monkeypatch.setattr(sophon, "_fetch_chunk_cached", slow_fetch)
    sophon.sync_package(build.package(), tmp_path, workers=8)
    assert (tmp_path / "pack" / "one.blk").read_bytes() == data
    assert busy[1] >= 6  # with 32-chunk batches this one file gave only two tasks
