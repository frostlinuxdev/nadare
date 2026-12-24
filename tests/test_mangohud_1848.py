# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game Performance overlay (MangoHud) setting (#1848)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context

from nadare.backends import czn as czn_pkg
from nadare.backends import direct_wuwa
from nadare.backends import wine as wine_mod
from nadare.backends.czn import backend as czn_backend
from nadare.core import backends as core_backends
from nadare.core import gamesandbox, mangohud, process


def _layer_dir(tmp_path: Path, filename: str = "MangoHud.x86_64.json") -> Path:
    """Create a fake Vulkan implicit_layer.d folder containing a MangoHud manifest."""
    root = tmp_path / "implicit_layer.d"
    root.mkdir(parents=True, exist_ok=True)
    (root / filename).write_text('{"layer": {"name": "VK_LAYER_MANGOHUD_overlay"}}\n')
    return root


def _ctx(profile: dict) -> SimpleNamespace:
    return SimpleNamespace(profile=profile)


# ---- 1. Option presence & defaults ----------------------------------------


@pytest.mark.parametrize(
    "kind",
    [
        "wine",
        "arknights-yostar",
        "stellasora-yostar",
        "stove-czn",
        "direct-wuwa",
        "launcher-nikke",
    ],
)
def test_option_present_for_wine_and_proton_games_with_default_off(kind: str) -> None:
    cls = core_backends.get(kind)
    matches = [opt for opt in cls.options if opt.key == mangohud.KEY]
    assert len(matches) == 1
    opt = matches[0]
    assert opt.label == "Performance overlay (MangoHud)"
    assert opt.kind == "choice"
    assert opt.default == "off"
    assert [label for label, _val in opt.choices] == [
        "Off",
        "FPS",
        "FPS and frame time",
        "Full",
    ]
    assert "org.freedesktop.Platform.VulkanLayer.MangoHud" in opt.help
    assert "Vulkan" in opt.help and "WineD3D" in opt.help


def test_off_adds_no_mangohud_variables_and_logs_nothing(tmp_path: Path) -> None:
    env: dict[str, str] = {"DISPLAY": ":0"}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({mangohud.KEY: "off"}),
        report=lines.append,
        layer_roots=[_layer_dir(tmp_path)],
    )
    assert "MANGOHUD" not in env
    assert "MANGOHUD_CONFIG" not in env
    assert lines == []


def test_unset_defaults_to_off(tmp_path: Path) -> None:
    env: dict[str, str] = {}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({}),
        report=lines.append,
        layer_roots=[_layer_dir(tmp_path)],
    )
    assert "MANGOHUD" not in env
    assert "MANGOHUD_CONFIG" not in env
    assert lines == []


# ---- 2. Presets & launch log line -----------------------------------------


@pytest.mark.parametrize(
    ("choice", "expected_config", "expected_label"),
    [
        ("fps", "fps_only,position=top-left", "FPS"),
        (
            "fps_frametime",
            "fps,frametime,frame_timing,position=top-left",
            "FPS and frame time",
        ),
        (
            "full",
            "fps,frametime,frame_timing,gpu_stats,cpu_stats,ram,vram,position=top-left",
            "Full",
        ),
    ],
)
def test_each_preset_sets_exact_env_and_logs_chosen_overlay(
    tmp_path: Path, choice: str, expected_config: str, expected_label: str
) -> None:
    env: dict[str, str] = {}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({mangohud.KEY: choice}),
        report=lines.append,
        layer_roots=[_layer_dir(tmp_path)],
    )
    assert env["MANGOHUD"] == "1"
    assert env["MANGOHUD_CONFIG"] == expected_config
    assert len(lines) == 1
    assert expected_label in lines[0]


# ---- 3. User MangoHud.conf ------------------------------------------------


def test_user_xdg_config_file_sets_only_mangohud_and_logs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_root = tmp_path / "xdg-cfg"
    conf = cfg_root / "MangoHud" / "MangoHud.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("fps_limit=60\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_root))

    env: dict[str, str] = {}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({mangohud.KEY: "full"}),
        report=lines.append,
        layer_roots=[_layer_dir(tmp_path)],
    )
    assert env["MANGOHUD"] == "1"
    assert "MANGOHUD_CONFIG" not in env
    assert len(lines) == 1
    assert str(conf) in lines[0]


def test_user_home_config_file_sets_only_mangohud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "userhome"
    conf = home / ".config" / "MangoHud" / "MangoHud.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("legacy_layout=0\n")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home))

    env: dict[str, str] = {}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({mangohud.KEY: "fps"}),
        report=lines.append,
        layer_roots=[_layer_dir(tmp_path)],
    )
    assert env["MANGOHUD"] == "1"
    assert "MANGOHUD_CONFIG" not in env
    assert len(lines) == 1
    assert str(conf) in lines[0]


# ---- 4. Host or profile extra_env wins ------------------------------------


def test_host_mangohud_config_wins(tmp_path: Path) -> None:
    env = {"MANGOHUD_CONFIG": "no_display,fps_limit=90"}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({mangohud.KEY: "full"}),
        report=lines.append,
        layer_roots=[_layer_dir(tmp_path)],
    )
    assert env["MANGOHUD"] == "1"
    assert env["MANGOHUD_CONFIG"] == "no_display,fps_limit=90"


def test_host_mangohud_off_wins(tmp_path: Path) -> None:
    env = {"MANGOHUD": "0"}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({mangohud.KEY: "full"}),
        report=lines.append,
        layer_roots=[_layer_dir(tmp_path)],
    )
    assert env["MANGOHUD"] == "0"
    assert "MANGOHUD_CONFIG" not in env
    assert lines == []


def test_profile_extra_env_mangohud_config_wins(tmp_path: Path) -> None:
    profile = {
        mangohud.KEY: "fps",
        "extra_env": {"MANGOHUD_CONFIG": "fps_limit=120"},
    }
    env: dict[str, str] = {}
    mangohud.apply_env(
        env,
        _ctx(profile),
        layer_roots=[_layer_dir(tmp_path)],
    )
    process.apply_extra_env(env, profile["extra_env"])
    assert env["MANGOHUD"] == "1"
    assert env["MANGOHUD_CONFIG"] == "fps_limit=120"


def test_profile_extra_env_mangohud_zero_wins(tmp_path: Path) -> None:
    profile = {
        mangohud.KEY: "full",
        "extra_env": {"MANGOHUD": "0"},
    }
    env: dict[str, str] = {}
    mangohud.apply_env(
        env,
        _ctx(profile),
        layer_roots=[_layer_dir(tmp_path)],
    )
    process.apply_extra_env(env, profile["extra_env"])
    assert env["MANGOHUD"] == "0"
    assert "MANGOHUD_CONFIG" not in env


# ---- 5. Not installed (no layer manifest) ---------------------------------


def test_no_layer_manifest_leaves_env_clean_and_logs_exact_message(tmp_path: Path) -> None:
    empty = tmp_path / "empty_layers"
    empty.mkdir()
    env: dict[str, str] = {}
    lines: list[str] = []
    mangohud.apply_env(
        env,
        _ctx({mangohud.KEY: "fps"}),
        report=lines.append,
        layer_roots=[empty, tmp_path / "nonexistent"],
    )
    assert "MANGOHUD" not in env
    assert "MANGOHUD_CONFIG" not in env
    assert lines == ["MangoHud is not installed, so the overlay is off"]


def test_flatpak_extension_layer_manifest_is_discovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext_root = tmp_path / "extensions" / "vulkan"
    layer_dir = ext_root / "MangoHud" / "share" / "vulkan" / "implicit_layer.d"
    layer_dir.mkdir(parents=True)
    manifest = layer_dir / "MangoHud.x86_64.json"
    manifest.write_text("{}\n")
    monkeypatch.setattr(mangohud, "_FLATPAK_VULKAN_EXTENSIONS", ext_root)
    roots = mangohud.default_layer_roots({"HOME": str(tmp_path / "nohome")})
    assert layer_dir in roots
    assert mangohud.find_layer_manifest([layer_dir]) == manifest


# ---- 6. Wine backend integration & CZN env-only (no mangohud wrapper) -----


def test_wine_backend_build_sets_mangohud_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    exe = game_dir / "game.exe"
    exe.write_bytes(b"MZ")
    fake_wine = tmp_path / "wine"
    fake_wine.write_text("#!/bin/sh\n")
    fake_wine.chmod(0o755)
    layers = _layer_dir(tmp_path)
    monkeypatch.setattr(mangohud, "default_layer_roots", lambda _env=None: (layers,))

    ctx = make_context(
        tmp_path,
        "wine",
        {
            "install_dir": str(game_dir),
            "exe_name": "game.exe",
            "wine_binary": str(fake_wine),
            "secure_mode": False,
            mangohud.KEY: "fps_frametime",
        },
    )
    backend = wine_mod.WineBackend(ctx)
    argv, env, _prefix, _target = backend.build()
    assert not any("mangohud" in Path(part).name.lower() for part in argv)
    assert env["MANGOHUD"] == "1"
    assert env["MANGOHUD_CONFIG"] == "fps,frametime,frame_timing,position=top-left"


def test_winegame_backend_prefix_command_sets_mangohud_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_wine = tmp_path / "wine"
    fake_wine.write_text("#!/bin/sh\n")
    fake_wine.chmod(0o755)
    layers = _layer_dir(tmp_path)
    monkeypatch.setattr(mangohud, "default_layer_roots", lambda _env=None: (layers,))

    ctx = make_context(
        tmp_path,
        "direct-wuwa",
        {
            "wine_binary": str(fake_wine),
            "secure_mode": False,
            mangohud.KEY: "full",
        },
    )
    backend = direct_wuwa.WutheringWavesBackend(ctx)
    argv, env = backend._prefix_command(["game.exe"])
    assert not any("mangohud" in Path(part).name.lower() for part in argv)
    assert env["MANGOHUD"] == "1"
    assert (
        env["MANGOHUD_CONFIG"]
        == "fps,frametime,frame_timing,gpu_stats,cpu_stats,ram,vram,position=top-left"
    )


def test_czn_setting_on_uses_env_only_without_mangohud_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proton = tmp_path / "proton"
    (proton / "files" / "bin").mkdir(parents=True)
    (proton / "proton").write_text("#!/bin/sh\n")
    (proton / "proton").chmod(0o755)
    fake_umu = tmp_path / "umu-run"
    fake_umu.write_text("#!/bin/sh\n")
    fake_umu.chmod(0o755)
    layers = _layer_dir(tmp_path)
    monkeypatch.setattr(mangohud, "default_layer_roots", lambda _env=None: (layers,))
    orig_which = czn_backend.shutil.which
    monkeypatch.setattr(
        czn_backend.shutil,
        "which",
        lambda name, *a, **k: (
            "/usr/bin/mangohud" if name == "mangohud" else orig_which(name, *a, **k)
        ),
    )
    monkeypatch.delenv("NADARE_MANGOHUD", raising=False)

    ctx = make_context(
        tmp_path,
        "stove-czn",
        {
            "runner": str(proton),
            "umu_binary": str(fake_umu),
            mangohud.KEY: "fps",
        },
    )
    backend = czn_pkg.CznBackend(ctx)
    monkeypatch.setattr(backend, "resolve_runner", lambda: (proton, "proton"))
    argv, env = backend._prefix_command(["stub.exe"])
    wrapped = backend._mangohud_wrap(argv, env)
    assert wrapped == argv
    assert not any(Path(part).name == "mangohud" for part in wrapped)
    assert env["MANGOHUD"] == "1"
    assert env["MANGOHUD_CONFIG"] == "fps_only,position=top-left"

    # Legacy NADARE_MANGOHUD=1 still wraps as before.
    monkeypatch.setenv("NADARE_MANGOHUD", "1")
    wrapped_legacy = backend._mangohud_wrap(argv, env)
    assert wrapped_legacy[:2] == ["/usr/bin/mangohud", "--dlsym"]


# ---- 7. Sandboxed launch keeps MANGOHUD variables -------------------------


def test_sandbox_wrap_keeps_mangohud_variables(tmp_path: Path) -> None:
    home = tmp_path / "home"
    prefix = home / ".local/share/nadare/games/g/prefix"
    game_dir = home / "Games/g"
    runtime = tmp_path / "runtime"
    for folder in (prefix, game_dir, runtime):
        folder.mkdir(parents=True)
    env = {
        "HOME": str(home),
        "DISPLAY": ":0",
        "XDG_RUNTIME_DIR": str(runtime),
        "WINEPREFIX": str(prefix),
        "MANGOHUD": "1",
        "MANGOHUD_CONFIG": "fps_only,position=top-left",
    }
    _argv, wrapped_env = gamesandbox.wrap(
        ["/usr/bin/umu-run", "game.exe"],
        env,
        prefix=prefix,
        install_dir=game_dir,
        home=home,
        bwrap="/usr/bin/bwrap",
    )
    assert wrapped_env["MANGOHUD"] == "1"
    assert wrapped_env["MANGOHUD_CONFIG"] == "fps_only,position=top-left"


def test_flatpak_sandbox_wrap_keeps_mangohud_variables(tmp_path: Path) -> None:
    home = tmp_path / "home"
    prefix = home / ".local/share/nadare/games/g/prefix"
    game_dir = home / "Games/g"
    runner_dir = home / ".local/share/nadare/runners/proton"
    env_dir = tmp_path / "envdir"
    for folder in (prefix, game_dir, runner_dir, env_dir):
        folder.mkdir(parents=True)
    env = {
        "HOME": str(home),
        "DISPLAY": ":0",
        "WINEPREFIX": str(prefix),
        "MANGOHUD": "1",
        "MANGOHUD_CONFIG": "fps,frametime,frame_timing,position=top-left",
    }
    _argv, _parent_env = gamesandbox.wrap_flatpak(
        [str(runner_dir / "proton"), "run", "game.exe"],
        env,
        prefix=prefix,
        install_dir=game_dir,
        runner_dir=runner_dir,
        home=home,
        env_dir=env_dir,
    )
    (env_file,) = list(env_dir.iterdir())
    entries = dict(chunk.split("=", 1) for chunk in env_file.read_text().split("\0") if chunk)
    assert entries["MANGOHUD"] == "1"
    assert entries["MANGOHUD_CONFIG"] == "fps,frametime,frame_timing,position=top-left"


@pytest.mark.parametrize("flatpak", [False, True])
def test_sandbox_exposes_only_overlay_snapshots(tmp_path, monkeypatch, flatpak):
    from nadare.core import sandboxed

    home = tmp_path / "home"
    config = home / ".config"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setattr(sandboxed.paths, "cache_dir", lambda: home / ".cache/nadare")
    prefix = home / "Games/Game/prefix"
    prefix.mkdir(parents=True)
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    env = {"HOME": str(home), "MANGOHUD": "1", "ENABLE_VKBASALT": "1"}
    for relative in ("MangoHud/MangoHud.conf", "vkBasalt/vkBasalt.conf"):
        path = config / relative
        path.parent.mkdir(parents=True)
        path.write_text(relative)
    logs = []
    obj = sandboxed.SandboxMixin()
    obj.info = logs.append
    obj.ctx = _ctx({mangohud.KEY: "full"})
    updated, files = obj._overlay_files(env)
    assert len(files) == 2
    assert updated["MANGOHUD_CONFIGFILE"] == str(files[0])
    assert updated["VKBASALT_CONFIG_FILE"] == str(files[1])
    assert [p.read_text() for p in files] == ["MangoHud/MangoHud.conf", "vkBasalt/vkBasalt.conf"]
    assert any("read-only" in line for line in logs)
    if flatpak:
        argv, _ = gamesandbox.wrap_flatpak(
            ["game"], updated, prefix=prefix, install_dir=None, runner_dir=None,
            home=home, env_dir=env_dir, read_only=files,
        )
        assert all(f"--sandbox-expose-path-ro={path}" in argv for path in files)
    else:
        argv, _ = gamesandbox.wrap(
            ["game"], updated, prefix=prefix, home=home, bwrap="/usr/bin/bwrap", read_only=files,
        )
        assert all(argv[argv.index(str(path)) - 1] == "--ro-bind" for path in files)
    assert str(config) not in " ".join(argv)
    obj._cleanup_sandbox_scratch()
    assert all(not p.exists() for p in files)


@pytest.mark.parametrize("case", [
    "symlink", "parent", "directory", "missing", "relative", "traversal", "override", "inline",
])
def test_overlay_rejects_unsafe_paths(tmp_path, monkeypatch, case):
    from nadare.core import sandboxed

    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "config"
    conf = root / "MangoHud/MangoHud.conf"
    root.mkdir()
    (tmp_path / "other").write_text("not an overlay")
    if case == "parent":
        (root / "MangoHud").symlink_to(tmp_path)
        (tmp_path / "MangoHud.conf").write_text("not an overlay")
    else:
        conf.parent.mkdir()
        if case == "directory":
            conf.mkdir()
        elif case == "symlink":
            conf.symlink_to(tmp_path / "other")
        elif case != "missing":
            conf.write_text("fps")
    xdg = {"relative": "config", "traversal": str(root / "../config")}.get(case, str(root))
    monkeypatch.setenv("XDG_CONFIG_HOME", xdg)
    env = {"MANGOHUD": "1"}
    if case == "override":
        env["MANGOHUD_CONFIGFILE"] = str(tmp_path / "other")
    if case == "inline":
        env["MANGOHUD_CONFIG"] = "fps_only"
    obj = sandboxed.SandboxMixin()
    obj.ctx = _ctx({mangohud.KEY: "full"})
    obj.info = lambda message: None
    updated, files = obj._overlay_files(env)
    assert not files
    assert updated["MANGOHUD_CONFIG"] == (
        "fps_only" if case == "inline" else mangohud.PRESETS["full"]
    )


@pytest.mark.parametrize("where", ["host", "profile"])
def test_a_config_file_the_player_named_is_not_overridden_by_the_preset(tmp_path, where):
    """MangoHud reads no file at all once ``MANGOHUD_CONFIG`` is set."""
    named = str(tmp_path / "mine.conf")
    profile: dict = {mangohud.KEY: "fps"}
    env: dict[str, str] = {}
    if where == "host":
        env["MANGOHUD_CONFIGFILE"] = named
    else:
        profile["extra_env"] = {"MANGOHUD_CONFIGFILE": named}
    logs: list[str] = []
    mangohud.apply_env(
        env,
        _ctx(profile),
        report=logs.append,
        layer_roots=[_layer_dir(tmp_path)],
        config_env={"HOME": str(tmp_path / "home")},
    )
    assert env["MANGOHUD"] == "1"
    assert "MANGOHUD_CONFIG" not in env
    assert len(logs) == 1 and "MANGOHUD_CONFIGFILE" in logs[0]
