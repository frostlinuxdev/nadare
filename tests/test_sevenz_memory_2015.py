# SPDX-License-Identifier: GPL-3.0-or-later
"""#2015 (audit 11-30 P03 F2): parallel 7z extraction stays within the free memory.

liblzma allocates each decoder's whole dictionary up front, and every worker has its own
decoder, so 8 workers on an archive packed with a 1 GiB dictionary wanted about 8 GiB. The
number of workers is now cut so their dictionaries fit in half of the free memory.
"""

from __future__ import annotations

from test_sevenz_parallel import ARCHIVE, CONTENT, Opener, tree

from nadare.core import sevenz

GIB = 1 << 30


def test_workers_are_cut_to_fit_half_the_free_memory():
    assert sevenz._memory_workers(8, GIB, 4 * GIB) == 2
    assert sevenz._memory_workers(8, 256 << 20, 16 * GIB) == 8
    assert sevenz._memory_workers(3, 64 << 20, 64 * GIB) == 3


def test_at_least_one_worker_always_runs():
    assert sevenz._memory_workers(8, GIB, 100 << 20) == 1


def test_unknown_free_memory_or_dictionary_changes_nothing():
    assert sevenz._memory_workers(8, GIB, None) == 8
    assert sevenz._memory_workers(8, 0, 4 * GIB) == 8


def test_free_memory_is_read_from_meminfo(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       32000000 kB\nMemAvailable:   12345678 kB\n")
    assert sevenz._available_memory(meminfo) == 12345678 * 1024
    meminfo.write_text("MemTotal:       32000000 kB\n")
    assert sevenz._available_memory(meminfo) is None
    assert sevenz._available_memory(tmp_path / "missing") is None


def test_a_large_dictionary_on_little_memory_runs_fewer_workers(tmp_path, monkeypatch):
    with open(ARCHIVE, "rb") as fh:
        folders = sevenz._parse_archive(fh).folders
    biggest = max(f["dict_size"] for folder in folders for f in folder.filters if "dict_size" in f)
    monkeypatch.setattr(sevenz, "_available_memory", lambda path=None: 4 * biggest)
    opener = Opener(delay=0.001)
    with open(ARCHIVE, "rb") as fh:
        sevenz.extract(fh, tmp_path / "out", workers=8, open_reader=opener)
    assert tree(tmp_path / "out") == CONTENT
    assert 1 <= len(opener.opened) <= 2
