# SPDX-License-Identifier: GPL-3.0-or-later
"""#2281 item 7: a file whose name only changed case is not a dropped file where case is ignored.

On a folder that ignores case (exFAT, NTFS, casefold), ``data/Case.pak`` and ``data/case.pak``
are one file: the update finds it current, and removing the old name would delete it, so the
next sync downloads it again. On a normal Linux folder they are two files and the old one goes.
"""

from __future__ import annotations

import pytest
import test_yostar_backend_directdl_1452 as base
import test_yostar_dropped_files_1452 as dropped

from nadare.core import directdl

cdn = base.cdn
_offline_machinery = base._offline_machinery
GAME = base.GAME

OLD = {**GAME, "data/Case.pak": b"C" * 64, "data/gone.bin": b"G" * 16}
NEW = {**GAME, "data/case.pak": b"C" * 64}


@pytest.mark.parametrize("ignores_case", [True, False])
def test_a_case_only_rename_is_kept_only_where_case_is_ignored(
    cdn, tmp_path, monkeypatch, ignores_case
):
    backend = dropped._install(cdn, tmp_path, OLD)
    root = backend.install_dir()
    probed: list[object] = []

    def probe(folder):
        probed.append(folder)
        return ignores_case

    monkeypatch.setattr(directdl, "_case_insensitive", probe)
    dropped._update(backend, cdn, tmp_path, NEW, "2.1.0")
    assert not (root / "data/gone.bin").exists()  # a real drop still goes
    assert (root / "data/case.pak").read_bytes() == NEW["data/case.pak"]
    assert (root / "data/Case.pak").exists() is ignores_case
    assert root in [type(root)(p) for p in probed]


def test_no_case_only_rename_needs_no_probe(cdn, tmp_path, monkeypatch):
    backend = dropped._install(cdn, tmp_path, {**GAME, "data/gone.bin": b"G" * 16})
    root = backend.install_dir()
    probed: list[object] = []
    monkeypatch.setattr(directdl, "_case_insensitive", lambda folder: probed.append(folder))
    dropped._update(backend, cdn, tmp_path, GAME, "2.1.0")
    assert not (root / "data/gone.bin").exists()
    assert root not in [type(root)(p) for p in probed]
