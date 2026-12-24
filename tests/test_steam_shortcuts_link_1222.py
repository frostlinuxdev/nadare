# SPDX-License-Identifier: GPL-3.0-or-later
"""#2673: a linked ``shortcuts.vdf`` (dotfile setups) stays a link when Nadare writes it."""

from __future__ import annotations

from nadare.core import shortcuts


def test_a_linked_shortcuts_file_stays_a_link(tmp_path, monkeypatch):
    monkeypatch.setattr(shortcuts, "steam_running", lambda **_kw: False)
    real = tmp_path / "dotfiles" / "shortcuts.vdf"
    real.parent.mkdir()
    real.write_bytes(shortcuts.vdf_dumps([{"AppName": "Other", "Exe": "/bin/true"}]))
    before = real.read_bytes()
    link = tmp_path / "shortcuts.vdf"
    link.symlink_to(real)

    assert shortcuts.add_steam_shortcut(link, "game", "Game", ["/usr/bin/nadare"])
    assert link.is_symlink()
    names = [entry["AppName"] for entry in shortcuts.vdf_loads(real.read_bytes(), strict=True)]
    assert names == ["Other", "Game"]

    assert shortcuts.remove_steam_shortcut(link, "game")
    assert link.is_symlink()
    assert real.read_bytes() == before
