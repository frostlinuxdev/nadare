# SPDX-License-Identifier: GPL-3.0-or-later
"""GitHub PR #5: clearing a file's range pieces never lists its whole folder.

``_clear_ranges`` ran after every finished file and listed the folder each time, so a game
with tens of thousands of files (Azur Promilia JP) spent most of a download listing folders.
Range pieces only exist next to their ``.ranges.json`` (written before the pieces, removed
after them), so without one there is nothing to clear and the folder is not read. With one,
or when forced, every name a supported worker count can use is removed by name.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core import download as dl


def _pieces(part: Path, workers: int) -> list[Path]:
    names = []
    for i in range(workers):
        names.append(part.with_name(f"{part.name}-{i}"))
        names.append(part.with_name(f"{part.name}-{i}.done"))
    return names


def _write(paths) -> None:
    for path in paths:
        path.write_bytes(b"x")


@pytest.fixture
def no_listing(monkeypatch):
    def refuse(self):
        raise AssertionError(f"listed {self}")

    monkeypatch.setattr(Path, "iterdir", refuse)


def test_no_range_state_means_the_folder_is_not_listed(tmp_path, no_listing):
    others = [tmp_path / f"asset{i}.bin" for i in range(200)]
    _write(others)
    part = tmp_path / "big.pak.part"
    dl._clear_ranges(part)
    assert all(p.exists() for p in others)


@pytest.mark.parametrize("workers", [2, 4, 7, dl._MAX_RANGE_WORKERS])
def test_pieces_of_any_worker_count_go_with_their_record(tmp_path, no_listing, workers):
    part = tmp_path / "big.pak.part"
    pieces = _pieces(part, workers)
    record = part.with_name(part.name + ".ranges.json")
    _write([*pieces, record])
    keep = [tmp_path / "big.pak", tmp_path / "big.pak.part-a", tmp_path / "other.pak.part-0"]
    _write(keep)
    dl._clear_ranges(part)
    assert not any(p.exists() for p in pieces)
    assert not record.exists()
    assert all(p.exists() for p in keep)


def test_forced_clear_removes_pieces_without_a_record(tmp_path, no_listing):
    part = tmp_path / "big.pak.part"
    pieces = _pieces(part, 3)
    _write(pieces)
    dl._clear_ranges(part)
    assert all(p.exists() for p in pieces), "unforced: no record, nothing is touched"
    dl._clear_ranges(part, force=True)
    assert not any(p.exists() for p in pieces)


def test_a_dangling_record_symlink_still_counts_as_state(tmp_path, no_listing):
    part = tmp_path / "big.pak.part"
    pieces = _pieces(part, 2)
    _write(pieces)
    part.with_name(part.name + ".ranges.json").symlink_to(tmp_path / "missing")
    dl._clear_ranges(part)
    assert not any(p.exists() for p in pieces)
    assert not part.with_name(part.name + ".ranges.json").is_symlink()
