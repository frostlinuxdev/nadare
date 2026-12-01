# SPDX-License-Identifier: GPL-3.0-or-later
"""#1825: Kuro games remove a dropped file no patch list names, using the install record.

Kuro's index only carries patch lists from a few recent versions (WuWa 3.8.0's game-data packs:
3.7.x only). A player still on 3.6 gets a full sync, and a file that came in 3.6 and was
dropped in 3.7 is named by no list the index still has, so it stayed: the #1292 "Fatal error"
pattern. Each finished sync records what it installed (#1837); a file in that record that the
new plan no longer lists, and that still matches the record, is now removed too. A changed one
stays, another WuWa tier's folder is never touched, and a plan that would drop most of what
was installed is not trusted for this.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import test_kuro_cleanup_reliable as kuro

from nadare.core import directdl as dd

wuwa = kuro.wuwa  # the fixture (assigned so pytest finds it here)

INSTALLED = Path(dd.STATE_DIR) / "installed-files.json"
BORN_36 = "Client/Content/Paks/pakchunk36-born-in-3.6.pak"  # no list names it


def _remote(root: Path, path: str) -> dd.RemoteFile:
    data = (root / path).read_bytes()
    return dd.RemoteFile(path, "https://x/" + path, len(data), hashlib.md5(data).hexdigest())


def _write(root: Path, path: str, data: bytes = b"nadare's bytes") -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_bytes(data)


def _record_previous(backend, root: Path, paths, version: str = "3.6.0") -> None:
    """What the finished sync of the version before left: its files and their md5s."""
    plan = dd.Plan(game_tag="wuwa", version=version, files=tuple(_remote(root, p) for p in paths))
    backend._remove_retired(plan, ())


def _current_paths(backend) -> list[str]:
    return [rf.path for rf in backend._load_manifest().files]


def test_a_recorded_file_the_new_version_dropped_is_removed(wuwa):
    backend, root, fetch, lines = wuwa
    _write(root, BORN_36)
    _record_previous(backend, root, [*_current_paths(backend), BORN_36])
    backend._remove_retired(backend._load_manifest(), ())
    assert not (root / BORN_36).exists()
    assert "leftover_files" not in backend.status().data
    assert any("no longer uses" in line for line in lines)
    # The record now describes the new version only.
    record = json.loads((root / INSTALLED).read_text(encoding="utf-8"))
    assert BORN_36 not in record["files"]


def test_a_recorded_file_the_player_changed_stays(wuwa):
    backend, root, fetch, lines = wuwa
    _write(root, BORN_36)
    _record_previous(backend, root, [*_current_paths(backend), BORN_36])
    (root / BORN_36).write_bytes(b"player's mod")
    backend._remove_retired(backend._load_manifest(), ())
    assert (root / BORN_36).read_bytes() == b"player's mod"
    assert any("kept 1 file" in line for line in lines)
    # A later sync still knows it and still keeps it.
    backend._remove_retired(backend._load_manifest(), ())
    assert (root / BORN_36).read_bytes() == b"player's mod"


def test_a_file_the_record_never_had_stays(wuwa):
    """Saves, mods and anything else Nadare did not install are not in the record."""
    backend, root, fetch, lines = wuwa
    _record_previous(backend, root, _current_paths(backend))
    backend._remove_retired(backend._load_manifest(), ())
    assert (root / "Client/mystery.dat").exists()
    assert (root / "Client/Content/Paks/~mods/mine.pak").exists()


def test_a_file_still_in_the_plan_under_another_case_stays(wuwa):
    backend, root, fetch, lines = wuwa
    current = backend._load_manifest().files[0].path
    upper = current.upper()
    record = {
        "game": "wuwa",
        "version": "3.6.0",
        "files": {
            upper: {
                "size": (root / current).stat().st_size,
                "md5": hashlib.md5((root / current).read_bytes()).hexdigest(),
            }
        },
    }
    (root / INSTALLED).parent.mkdir(parents=True, exist_ok=True)
    (root / INSTALLED).write_text(json.dumps(record), encoding="utf-8")
    backend._remove_retired(backend._load_manifest(), ())
    assert (root / current).exists()


def test_another_wuwa_tier_is_left_to_the_cleanup_offer(wuwa):
    """The chosen tier is HD; an SD file in the record belongs to the tier cleanup (#990)."""
    backend, root, fetch, lines = wuwa
    sd_file = "Client/Content/SD/Paks/sd-only.pak"
    _write(root, sd_file)
    _record_previous(backend, root, [*_current_paths(backend), sd_file])
    backend._remove_retired(backend._load_manifest(), ())
    assert (root / sd_file).exists()


def test_a_plan_that_drops_most_of_the_install_is_not_trusted(wuwa):
    """A truncated or wrong file list must not empty the game folder by record."""
    backend, root, fetch, lines = wuwa
    many = [f"Client/Content/Paks/chunk{i}.pak" for i in range(120)]
    for path in many:
        _write(root, path)
    _record_previous(backend, root, [*_current_paths(backend), *many])
    backend._remove_retired(backend._load_manifest(), ())
    assert all((root / path).exists() for path in many)
    assert any("not removing" in line for line in lines)


def test_without_a_record_nothing_changes(wuwa):
    backend, root, fetch, lines = wuwa
    _write(root, BORN_36)
    backend._remove_retired(backend._load_manifest(), ())
    assert (root / BORN_36).exists()


def test_the_patch_list_names_still_go_as_before(wuwa):
    backend, root, fetch, lines = wuwa
    _write(root, BORN_36)
    _record_previous(backend, root, [*_current_paths(backend), BORN_36])
    backend._remove_retired(backend._load_manifest(), ())
    assert kuro._left(root) == []


def test_pgr_removes_by_record_too(tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends import direct

    ctx = make_context(tmp_path, "direct-pgr", {"prefix": str(tmp_path / "pfx")})
    backend = direct.PgrBackend(ctx)
    root = backend.install_dir()
    keep, dropped = "PGR.exe", "PGR_Data/StreamingAssets/old.bundle"
    _write(root, keep, b"MZ")
    _write(root, dropped)
    monkeypatch.setattr(direct, "patch_list_fetch", kuro.Fetch())
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    monkeypatch.setattr(backend, "info", lambda text: None)
    old = dd.Plan(
        game_tag="pgr", version="4.0.0", files=(_remote(root, keep), _remote(root, dropped))
    )
    backend._remove_retired(old, ())
    assert (root / dropped).exists()  # still in that plan
    new = dd.Plan(game_tag="pgr", version="4.1.0", files=(_remote(root, keep),))
    backend._remove_retired(new, ())
    assert not (root / dropped).exists()
    assert (root / keep).exists()


def test_a_game_that_does_not_tidy_is_unchanged(tmp_path):
    """Only Kuro's games remove by record here; BPSR and Yostar have their own lists."""
    from nadare.backends.direct import DirectBackend

    assert DirectBackend.tidies_retired is False
