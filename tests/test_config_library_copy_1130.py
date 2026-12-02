# SPDX-License-Identifier: GPL-3.0-or-later
"""A save that finds the whole library gone on disk keeps a copy first (audit 11-30 P09 F3).

Another writer that left ``"profiles": {}`` (a fresh start after quarantining a broken file, a
script, a restore) made the next save here drop every game as "removed elsewhere" and replace
the file, with no copy anywhere. Removals still win; the library this process had is now kept
beside the config so it can be restored.
"""

from __future__ import annotations

import json

from nadare.core.config import Config


def _copies(path):
    return sorted(path.parent.glob(f"{path.name}.library-*"))


def test_a_library_emptied_elsewhere_is_copied_before_the_save(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.add_profile("g1", backend="wine", title="G1")
    cfg.add_profile("g2", backend="wine", title="G2")
    cfg.save()
    schema = json.loads(path.read_text())["schema"]
    path.write_text(json.dumps({"schema": schema, "profiles": {}}))
    cfg.set_favourite("g1", True)
    cfg.save()
    copies = _copies(path)
    assert len(copies) == 1
    kept = json.loads(copies[0].read_text())
    assert set(kept["profiles"]) == {"g1", "g2"}
    assert Config.load(copies[0]).profiles["g2"]["title"] == "G2"


def test_one_game_removed_elsewhere_makes_no_copy(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.add_profile("g1", backend="wine", title="G1")
    cfg.add_profile("g2", backend="wine", title="G2")
    cfg.save()
    other = Config.load(path)
    other.remove_profile("g1")
    other.save()
    cfg.set_favourite("g2", True)
    cfg.save()
    assert not _copies(path)
    assert set(Config.load(path).profiles) == {"g2"}


def test_an_empty_library_saved_again_makes_no_copy(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.save()
    cfg.save()
    assert not _copies(path)
