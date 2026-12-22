# SPDX-License-Identifier: GPL-3.0-or-later

import pytest

from nadare.core import shortcuts


@pytest.mark.parametrize("prefix", ["%command% ", "A=1 %command% wrap %command% ", ""])
def test_switch_install_twice(tmp_path, monkeypatch, prefix):
    monkeypatch.setattr(shortcuts, "steam_running", lambda: False)
    monkeypatch.setattr(shortcuts, "_host_exists", lambda path: False)
    monkeypatch.setattr(shortcuts, "_host_home", lambda: tmp_path)
    path = tmp_path / "Ana's 雪" / "shortcuts.vdf"
    path.parent.mkdir()
    profile = 'Ana\'s "雪" \\ %command% game'
    old = ["flatpak", "run", shortcuts.FLATPAK_ID]
    new = [str(path.parent / "Nadare.AppImage")]
    assert shortcuts.add_steam_shortcut(path, profile, "Old", old, icon="a")
    (entry,) = shortcuts.vdf_loads(path.read_bytes())
    entry["LaunchOptions"] = prefix + entry["LaunchOptions"]
    entry.pop("tags", None)
    path.write_bytes(shortcuts.vdf_dumps([entry]))
    assert shortcuts.add_steam_shortcut(path, profile, "New", new, icon="a")
    (repaired,) = shortcuts.vdf_loads(path.read_bytes())
    assert repaired["LaunchOptions"] == prefix + shortcuts._steam_launch_options(profile, new)
    assert shortcuts._steam_shortcut_profile(repaired) == profile
    assert not shortcuts.add_steam_shortcut(path, profile, "New", new, icon="a")
