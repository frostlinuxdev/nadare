# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A runner that Nadare linked into Steam: in use, followed by a move, repaired when it broke."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nadare.core import flatpakmove, graphics, paths, runners, steamglue, steamsetup
from nadare.core.backends import BackendError
from nadare.core.config import Config
from tests.runner_layout import make_runner
from tests.test_1353_move_to_flatpak import FakeFlatpak

TOOL = "dwproton-11.0-9-x86_64"
GAME = steamsetup.GAMES[0]


def _mapping(*entries: tuple[str, str]) -> str:
    rows = "".join(f'"{app}"\n{{\n"name"\t\t"{tool}"\n}}\n' for app, tool in entries)
    return (
        '"InstallConfigStore"\n{\n"Software"\n{\n"Valve"\n{\n"Steam"\n{\n'
        f'"CompatToolMapping"\n{{\n{rows}}}\n}}\n}}\n}}\n}}\n'
    )


@pytest.fixture
def steam(tmp_path, monkeypatch):
    """A home with Steam and one older Nadare runner linked into it."""
    home = tmp_path / "home"
    for key, rel in (("DATA", ".local/share"), ("CONFIG", ".config"),
                     ("STATE", ".local/state"), ("CACHE", ".cache")):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(home / rel))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    root = home / ".local/share/Steam"
    (root / "steamapps").mkdir(parents=True)
    (root / "config").mkdir()
    runner = make_runner(paths.runners_dir() / TOOL)
    assert steamglue.ensure_steam_tool(root, runner) == TOOL
    return home, root, runner


def _users(runner: Path) -> list[str]:
    return runners.runner_usage({})[str(runner)]


def test_a_runner_a_steam_game_uses_is_in_use(steam):
    _home, root, runner = steam
    (root / "config/config.vdf").write_text(_mapping((GAME.app_id, TOOL), ("0", TOOL)))
    assert _users(runner) == [f"{GAME.game} (Steam)", "Steam (all games)"]
    assert runner not in runners.unused_old_runners({})


def test_an_unknown_steam_game_is_named_by_its_number(steam):
    _home, root, runner = steam
    (root / "config/config.vdf").write_text(_mapping(("99999999", TOOL)))
    assert _users(runner) == ["Steam game 99999999"]


@pytest.mark.parametrize("text", [None, '"InstallConfigStore" {', "junk"])
def test_when_steam_cannot_be_read_a_linked_runner_counts_as_used(steam, text):
    _home, root, runner = steam
    if text is not None:
        (root / "config/config.vdf").write_text(text)
    assert _users(runner) == ["Steam"]


def test_a_linked_runner_no_steam_game_uses_is_free(steam):
    _home, root, runner = steam
    (root / "config/config.vdf").write_text(_mapping((GAME.app_id, "proton_9")))
    assert _users(runner) == []
    assert runner in runners.unused_old_runners({})


def test_a_steam_tool_of_the_same_name_does_not_hold_nadares_copy(steam):
    _home, root, runner = steam
    link = root / "compatibilitytools.d" / TOOL
    link.unlink()
    link.mkdir()
    (root / "config/config.vdf").write_text(_mapping((GAME.app_id, TOOL)))
    assert _users(runner) == []


def _config() -> Config:
    cfg = Config.load(paths.config_file())
    cfg.save()
    return cfg


def test_the_link_follows_a_move_to_the_flatpak(steam):
    home, root, runner = steam
    tools = root / "compatibilitytools.d"
    (tools / "other").symlink_to(home / "elsewhere")
    flatpakmove.move(_config(), home=home, run=FakeFlatpak())
    moved = flatpakmove.targets(home)[0] / "runners" / TOOL
    assert not runner.exists() and moved.is_dir()
    assert (tools / TOOL).readlink() == moved
    assert (tools / "other").readlink() == home / "elsewhere"
    assert sorted(p.name for p in tools.iterdir()) == sorted([TOOL, "other"])


def test_the_link_follows_a_move_finished_at_the_next_start(steam, monkeypatch):
    home, root, _runner = steam

    def killed(name, action):
        action()
        if name == "data":
            raise KeyboardInterrupt

    cfg = _config()
    monkeypatch.setattr(flatpakmove, "_step", killed)
    with pytest.raises(KeyboardInterrupt):
        flatpakmove.move(cfg, home=home, run=FakeFlatpak())
    assert flatpakmove.finish_interrupted(home=home)
    assert (root / "compatibilitytools.d" / TOOL).is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write in a folder of any mode")
def test_a_link_that_cannot_be_changed_never_stops_the_move(steam):
    home, root, _runner = steam
    tools = root / "compatibilitytools.d"
    cfg = _config()
    tools.chmod(0o500)
    try:
        notes = flatpakmove.move(cfg, home=home, run=FakeFlatpak())
    finally:
        tools.chmod(0o700)
    assert (flatpakmove.targets(home)[1] / "config.json").exists()
    assert any(TOOL in note and "Set up" in note for note in notes)


def _broken(root: Path) -> Path:
    link = root / "compatibilitytools.d" / TOOL
    link.unlink()
    link.symlink_to(root.parent / "gone" / TOOL)
    return link


def test_a_broken_link_is_replaced(steam):
    _home, root, runner = steam
    link = _broken(root)
    assert steamglue.ensure_steam_tool(root, runner) == TOOL
    assert link.resolve() == runner.resolve()


def test_a_working_link_to_another_tool_is_kept(steam):
    _home, root, runner = steam
    link = _broken(root)
    link.resolve().mkdir(parents=True)
    with pytest.raises(BackendError, match="different tool"):
        steamglue.ensure_steam_tool(root, runner)
    assert link.resolve() != runner.resolve()


@pytest.mark.parametrize(("host_says", "broken"), [(0, True), (1, False), (127, False)])
def test_in_the_flatpak_the_host_decides_whether_a_link_is_broken(
    steam, monkeypatch, host_says, broken
):
    _home, root, _runner = steam
    link = _broken(root)
    asked: list[list[str]] = []
    monkeypatch.setattr(steamglue.sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(steamglue, "run", lambda argv: asked.append(argv) or host_says)
    assert steamglue.broken_tool(root, TOOL) is broken
    assert asked == [["test", "!", "-e", str(link)]]


def _runner_step(root: Path) -> steamsetup.SetupItem:
    plan = steamglue.plan_for(DW.app_id, root=root, vulkan_version="1.4.0", wayland_session=False)
    return next(item for item in plan.items if item.key == "runner")


DW = next(game for game in steamsetup.GAMES if game.runner == "dwproton")


def test_set_up_offers_the_runner_again_when_the_link_is_broken(steam):
    _home, root, _runner = steam
    game = root / "steamapps" / f"appmanifest_{DW.app_id}.acf"
    game.write_text('"AppState"\n{\n"installdir"\t\t"game"\n}\n')
    (root / "steamapps/common/game").mkdir(parents=True)
    (root / "config/config.vdf").write_text(_mapping((DW.app_id, TOOL)))
    assert _runner_step(root).state == steamsetup.STATE_DONE
    _broken(root)
    step = _runner_step(root)
    assert (step.state, step.action) == (steamsetup.STATE_RECOMMENDED, "set_runner")
    assert TOOL in step.detail


def test_a_runner_linked_under_its_second_name_is_in_use(steam):
    _home, root, runner = steam
    alias = runner.with_name("dwproton-alias")
    alias.symlink_to(runner)
    steamglue.ensure_steam_tool(root, alias)
    (root / "config/config.vdf").write_text(_mapping((GAME.app_id, alias.name)))
    usage = runners.runner_usage({})
    assert usage[str(runner)] == usage[str(alias)] == [f"{GAME.game} (Steam)"]


@pytest.mark.parametrize(("loader_only", "family"), [(True, "ge"), (False, "dwproton")])
def test_the_runner_step_takes_the_family_the_checklist_showed(
    steam, monkeypatch, loader_only, family
):
    """The version of the Vulkan loader alone says nothing about the graphics card."""
    _home, root, _runner = steam
    game = next(game for game in steamsetup.GAMES if game.runner == "ge")
    info = graphics.VulkanInfo(available=True, api_version="1.2.0", loader_only=loader_only)
    monkeypatch.setattr(graphics, "vulkan_info", lambda: info)
    asked: list[str] = []

    def fetch(name, **_kwargs):
        asked.append(name)
        raise RuntimeError("stop here")

    monkeypatch.setattr(runners, "ensure_pinned", fetch)
    step = steamsetup.SetupItem("runner", "", steamsetup.STATE_TODO, action="set_runner")
    steamglue.make_actions(game.app_id, root=root)(step)
    shown = steamsetup.runner_family_for(game, steamglue.gpu_vulkan_version())
    assert asked == [shown] == [family]
