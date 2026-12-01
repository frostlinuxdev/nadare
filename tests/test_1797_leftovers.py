# SPDX-License-Identifier: GPL-3.0-or-later
"""#1797: leftovers that can never be cleared, and an unsafe leftovers.json.

1. A dropped path that is now a folder is not a leftover Repair can remove: it must not be
   recorded (nor reported in status) as one.
2. A leftovers.json naming an unsafe path (the game can write its folder) must not break the
   update that reads it, nor any later one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import test_bpsr_source as bpsr
from test_bpsr_source import _backend, _FakeTransport, _publish

from nadare.core import directdl as dd
from nadare.core import installedfiles, kuropatch

TREE = "release_4.4"


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> _FakeTransport:
    return bpsr.transport.__wrapped__(monkeypatch)


def _leftovers(root: Path) -> Path:
    return root / dd.STATE_DIR / "leftovers.json"


@pytest.mark.parametrize("with_record", [True, False], ids=["recorded", "pre-1837-install"])
def test_a_dropped_path_that_became_a_folder_is_not_a_leftover(
    transport: _FakeTransport, tmp_path: Path, with_record: bool
):
    _publish(transport, TREE, "1.0.0", {"BPSR.exe": b"MZ", "BPSR_Data/res": b"file"})
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()
    # The player (or a mod) put a folder where the dropped file was.
    (root / "BPSR_Data/res").unlink()
    (root / "BPSR_Data/res").mkdir()
    (root / "BPSR_Data/res/mine.txt").write_text("keep")
    if not with_record:  # an install from before #1837 has no record of its files
        (root / dd.STATE_DIR / installedfiles.NAME).unlink()

    _publish(transport, TREE, "1.1.0", {"BPSR.exe": b"MZ"})
    b.update()
    assert (root / "BPSR_Data/res/mine.txt").read_text() == "keep"
    assert "leftover_files" not in b.status().data
    b.repair()
    assert (root / "BPSR_Data/res/mine.txt").read_text() == "keep"
    assert "leftover_files" not in b.status().data


def test_an_unsafe_name_in_leftovers_json_does_not_break_updates(
    transport: _FakeTransport, tmp_path: Path
):
    _publish(transport, TREE, "1.0.0", {"BPSR.exe": b"MZ", "BPSR_Data/a.pak": b"a"})
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    _leftovers(root).write_text(
        json.dumps({"version": "1.0.0", "names": ["../outside.txt", "/etc/passwd", "ok.txt"]}),
        encoding="utf-8",
    )
    assert "leftover_files" not in b.status().data  # unsafe names are not counted

    _publish(transport, TREE, "1.1.0", {"BPSR.exe": b"MZ", "BPSR_Data/b.pak": b"b"})
    b.update()  # must not raise
    assert outside.read_text() == "keep"
    assert not (root / "BPSR_Data/a.pak").exists()
    record = json.loads((root / dd.STATE_DIR / "manifest-files.json").read_text("utf-8"))
    assert record["version"] == "1.1.0"

    _publish(transport, TREE, "1.2.0", {"BPSR.exe": b"MZ"})
    b.update()
    assert not (root / "BPSR_Data/b.pak").exists()
    assert outside.read_text() == "keep"


def test_delete_retired_skips_an_unsafe_name(tmp_path: Path):
    root = tmp_path / "game"
    root.mkdir()
    (root / "gone.pak").write_text("x")
    (tmp_path / "outside.txt").write_text("keep")
    removed = kuropatch.delete_retired(root, ("../outside.txt", "/abs", "gone.pak"))
    assert removed == 1
    assert (tmp_path / "outside.txt").read_text() == "keep"
