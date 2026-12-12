# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for b34 Sandbox protections (#2318, #2319, #2320, #2321)."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from nadare.backends import direct, webview2_signin, wine
from nadare.backends.czn import backend as czn_backend
from nadare.backends.winegame_parts import launching as wg_launching
from nadare.core import (
    endfield_shim,
    gamesandbox,
    netmarble,
    strinova_launcher,
    webview2,
    winereg,
)
from nadare.core import (
    sandbox as core_sandbox,
)
from tests._backend_helpers import make_context, write_exe

# ---------------------------------------------------------------------------
# #2318: _run_in_prefix wraps commands in the Sandbox when Sandbox is enabled
# ---------------------------------------------------------------------------


def test_winegame_run_in_prefix_wraps_when_sandbox_on_2318(tmp_path: Path, monkeypatch) -> None:
    backend = direct.MongilBackend(make_context(tmp_path, "direct-mongil", {"secure_mode": True}))
    installer = tmp_path / "cache" / "vc_redist.x64.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"MZ")
    reg = tmp_path / "cache" / "vcruntime.reg"
    reg.write_text("REGEDIT4\n", encoding="utf-8")

    prefix_calls: list[dict] = []
    wrap_calls: list[dict] = []
    stream_calls: list[list[str]] = []

    def fake_prefix_command(args, extra_env=None, *, sandboxed=False):
        prefix_calls.append({"args": list(args), "sandboxed": sandboxed})
        return ["umu-run", *args], {"WINEPREFIX": str(backend.prefix())}

    def fake_secure_wrap(argv, env, **kwargs):
        wrap_calls.append({"argv": list(argv), **kwargs})
        return ["bwrap", "--", *argv], env

    monkeypatch.setattr(backend, "_prefix_command", fake_prefix_command)
    monkeypatch.setattr(backend, "_secure_wrap", fake_secure_wrap)
    monkeypatch.setattr(
        wg_launching, "stream", lambda cmd, env, **kw: stream_calls.append(list(cmd)) or 0
    )

    rc = backend._run_in_prefix([str(installer), "/install", "/quiet"])
    assert rc == 0
    assert prefix_calls == [{"args": [str(installer), "/install", "/quiet"], "sandboxed": True}]
    assert len(wrap_calls) == 1
    assert list(wrap_calls[0]["read_only"]) == [installer]
    assert stream_calls[0][0] == "bwrap"

    # Windows Z:\ path (used by vcredist regedit import) is also passed read-only.
    wrap_calls.clear()
    z_arg = "Z:" + str(reg).replace("/", "\\")
    rc2 = backend._run_in_prefix(["regedit", "/S", z_arg])
    assert rc2 == 0
    assert list(wrap_calls[0]["read_only"]) == [reg]


def test_winegame_run_in_prefix_waits_for_wrapped_direct_proton_2318(
    tmp_path: Path, monkeypatch
) -> None:
    """The Flatpak's ``proton run`` path still waits for Wine when the command is wrapped."""
    backend = direct.MongilBackend(make_context(tmp_path, "direct-mongil", {"secure_mode": True}))
    direct_cmd = ["/runner/proton", "run", "setup.exe"]
    waited: list[list[str]] = []

    monkeypatch.setattr(
        backend,
        "_prefix_command",
        lambda args, extra_env=None, *, sandboxed=False: (list(direct_cmd), {}),
    )
    monkeypatch.setattr(
        backend,
        "_secure_wrap",
        lambda argv, env, **kw: (["/bin/sh", "-c", "x", "flatpak-spawn", *argv], env),
    )
    monkeypatch.setattr(
        backend, "_wait_for_direct_proton", lambda argv, env: waited.append(list(argv))
    )
    monkeypatch.setattr(wg_launching, "stream", lambda cmd, env, **kw: 0)

    assert backend._run_in_prefix(["setup.exe"]) == 0
    assert waited == [direct_cmd]


def test_winegame_run_in_prefix_unwrapped_when_sandbox_off_2318(
    tmp_path: Path, monkeypatch
) -> None:
    backend = direct.MongilBackend(make_context(tmp_path, "direct-mongil", {"secure_mode": False}))
    wrap_called = False

    def fake_secure_wrap(*args, **kwargs):
        nonlocal wrap_called
        wrap_called = True
        return args[0], args[1]

    stream_calls: list[list[str]] = []
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args: (["umu-run", *args], {"WINEPREFIX": "p"})
    )
    monkeypatch.setattr(backend, "_secure_wrap", fake_secure_wrap)
    monkeypatch.setattr(
        wg_launching, "stream", lambda cmd, env, **kw: stream_calls.append(list(cmd)) or 0
    )

    assert backend._run_in_prefix(["winecfg"]) == 0
    assert not wrap_called
    assert stream_calls == [["umu-run", "winecfg"]]


def test_wine_backend_run_in_prefix_wraps_when_sandbox_on_2318(tmp_path: Path, monkeypatch) -> None:
    exe = tmp_path / "game" / "game.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    backend = wine.WineBackend(
        make_context(
            tmp_path,
            "wine",
            {"exe": str(exe), "prefix": str(tmp_path / "pfx"), "secure_mode": True},
        )
    )
    installer = tmp_path / "vc_redist.x64.exe"
    installer.write_bytes(b"MZ")
    prefix_calls: list[bool] = []
    wrap_calls: list[dict] = []
    stream_calls: list[list[str]] = []

    def fake_prefix_command(args, *, sandboxed=False):
        prefix_calls.append(sandboxed)
        return ["wine", *args], {"WINEPREFIX": str(backend._prefix())}

    def fake_secure_wrap(argv, env, **kwargs):
        wrap_calls.append({"argv": list(argv), **kwargs})
        return ["bwrap", "--", *argv], env

    monkeypatch.setattr(backend, "_prefix_command", fake_prefix_command)
    monkeypatch.setattr(backend, "_secure_wrap", fake_secure_wrap)
    monkeypatch.setattr(wine, "stream", lambda cmd, env, **kw: stream_calls.append(list(cmd)) or 0)

    assert backend._run_in_prefix([str(installer), "/quiet"]) == 0
    assert prefix_calls == [True]
    assert list(wrap_calls[0]["read_only"]) == [installer]
    assert stream_calls[0][0] == "bwrap"


def test_czn_run_in_prefix_wraps_when_sandbox_on_2318(tmp_path: Path, monkeypatch) -> None:
    backend = czn_backend.CznBackend(make_context(tmp_path, "czn", {"secure_mode": True}))
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"MZ")
    prefix_calls: list[bool] = []
    wrap_calls: list[dict] = []
    stream_calls: list[list[str]] = []

    def fake_prefix_command(args, extra_env=None, *, sandboxed=False):
        prefix_calls.append(sandboxed)
        return ["umu-run", *args], {"WINEPREFIX": str(backend.prefix())}

    def fake_secure_wrap(argv, env, **kwargs):
        wrap_calls.append({"argv": list(argv), **kwargs})
        return ["bwrap", "--", *argv], env

    monkeypatch.setattr(backend, "_prefix_command", fake_prefix_command)
    monkeypatch.setattr(backend, "_secure_wrap", fake_secure_wrap)
    monkeypatch.setattr(
        backend, "_stream", lambda cmd, env, **kw: stream_calls.append(list(cmd)) or 0
    )

    assert backend._run_in_prefix([str(installer), "/silent"]) == 0
    assert prefix_calls == [True]
    assert list(wrap_calls[0]["read_only"]) == [installer]
    assert stream_calls[0][0] == "bwrap"


def test_webview2_signin_wraps_when_sandbox_on_2318(tmp_path: Path, monkeypatch) -> None:
    backend = direct.Gfl2HaoplayBackend(
        make_context(tmp_path, "direct-gfl2-haoplay", {"secure_mode": True})
    )
    installer = tmp_path / "webview2.exe"
    installer.write_bytes(b"MZ")
    captured: dict = {}
    prefix_calls: list[bool] = []
    wrap_calls: list[dict] = []
    stream_calls: list[list[str]] = []

    monkeypatch.setattr(webview2, "ensure", lambda prefix, **kw: captured.update(kw))

    def fake_prefix_command(args, extra_env=None, *, sandboxed=False):
        prefix_calls.append(sandboxed)
        return ["umu-run", *args], {"WINEPREFIX": str(backend.prefix())}

    def fake_secure_wrap(argv, env, **kwargs):
        wrap_calls.append({"argv": list(argv), **kwargs})
        return ["bwrap", "--", *argv], env

    monkeypatch.setattr(backend, "_prefix_command", fake_prefix_command)
    monkeypatch.setattr(backend, "_secure_wrap", fake_secure_wrap)
    monkeypatch.setattr(
        webview2_signin, "stream", lambda cmd, env, **kw: stream_calls.append(list(cmd)) or 0
    )

    backend._ensure_webview2()
    assert captured["run_in_prefix"]([str(installer), "/silent", "/install"]) == 0
    assert prefix_calls == [True]
    assert list(wrap_calls[0]["read_only"]) == [installer]
    assert stream_calls[0][0] == "bwrap"


def test_run_in_prefix_produces_bwrap_ro_bind_for_installer_2318(
    tmp_path: Path, monkeypatch
) -> None:
    """End-to-end through _secure_wrap + gamesandbox.wrap: bwrap gets --ro-bind for installer."""
    backend = direct.MongilBackend(make_context(tmp_path, "direct-mongil", {"secure_mode": True}))
    backend.prefix().mkdir(parents=True, exist_ok=True)
    installer = tmp_path / "cache" / "vc_redist.x64.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"MZ")
    fake_bwrap = write_exe(tmp_path / "bin" / "bwrap")
    monkeypatch.setattr(
        gamesandbox, "locate", lambda: gamesandbox.Located(str(fake_bwrap), found=True)
    )
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args, sandboxed=False: (["/usr/bin/wine", *args], {})
    )
    seen: list[list[str]] = []
    monkeypatch.setattr(wg_launching, "stream", lambda cmd, env, **kw: seen.append(list(cmd)) or 0)

    assert backend._run_in_prefix([str(installer), "/quiet"]) == 0
    argv = seen[0]
    assert argv[0] == str(fake_bwrap)
    ro_pairs = [(argv[i + 1], argv[i + 2]) for i, tok in enumerate(argv) if tok == "--ro-bind"]
    assert (str(installer.resolve()), str(installer.resolve())) in ro_pairs


# ---------------------------------------------------------------------------
# #2319: refuse symlinked user.reg / system.reg in host-side registry helpers
# ---------------------------------------------------------------------------


def test_netmarble_refuses_symlinked_user_reg_2319(tmp_path: Path) -> None:
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("TOP-SECRET-VALUE\n", encoding="utf-8")
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    reg = prefix / "user.reg"
    reg.symlink_to(secret)

    assert netmarble.ensure_wine_device_key(prefix, "a" * 32) is False
    assert reg.is_symlink()
    assert os.readlink(reg) == str(secret)
    assert secret.read_text(encoding="utf-8") == "TOP-SECRET-VALUE\n"

    # A regular user.reg still gets the key.
    reg.unlink()
    reg.write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
    assert netmarble.ensure_wine_device_key(prefix, "a" * 32) is True
    assert '"NMDeviceKey"="' + "a" * 32 + '"' in reg.read_text(encoding="utf-8")


def test_winereg_refuses_symlinked_user_reg_2319(tmp_path: Path) -> None:
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("TOP-SECRET-VALUE\n", encoding="utf-8")
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    reg = prefix / "user.reg"
    reg.symlink_to(secret)

    assert (
        winereg.set_user_value(prefix, r"Software\Wine\AppDefaults\game.exe", "Version", "win7")
        is False
    )
    assert reg.is_symlink()
    assert os.readlink(reg) == str(secret)
    assert secret.read_text(encoding="utf-8") == "TOP-SECRET-VALUE\n"

    # A regular user.reg still gets the value.
    reg.unlink()
    reg.write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
    assert (
        winereg.set_user_value(prefix, r"Software\Wine\AppDefaults\game.exe", "Version", "win7")
        is True
    )
    assert '"Version"="win7"' in reg.read_text(encoding="utf-8")


def test_webview2_registered_refuses_symlinked_system_reg_2319(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    wv_exe = (
        prefix
        / "drive_c/Program Files (x86)/Microsoft/EdgeWebView/Application/1.0/msedgewebview2.exe"
    )
    wv_exe.parent.mkdir(parents=True)
    wv_exe.write_bytes(b"MZ")
    outside = tmp_path / "outside-reg.txt"
    outside.write_text(f'\n{webview2._CLIENT_KEY} 12345\n"pv"="1.0"\n', encoding="utf-8")
    reg = prefix / "system.reg"
    reg.symlink_to(outside)

    assert webview2.registered(prefix) is False

    reg.unlink()
    reg.write_text(outside.read_text(encoding="utf-8"), encoding="utf-8")
    assert webview2.registered(prefix) is True


# ---------------------------------------------------------------------------
# #2320: endfield_shim refuses symlinks in prefix source and stage paths
# ---------------------------------------------------------------------------


def test_endfield_find_and_obtain_refuse_symlinked_games_exe_2320(tmp_path: Path) -> None:
    secret = tmp_path / "outside-secret.bin"
    secret.write_bytes(b"MZ-SECRET-DATA")
    prefix = tmp_path / "prefix"
    ver_dir = prefix / "drive_c" / "Program Files" / "GRYPHLINK" / "99.99"
    ver_dir.mkdir(parents=True)
    (ver_dir / "Games.exe").symlink_to(secret)

    assert endfield_shim.find_games_exe(prefix) is None

    cache = tmp_path / "data" / "shim" / "Games.exe"
    with pytest.raises(endfield_shim.ShimError):
        endfield_shim._obtain_games(
            prefix,
            cache,
            fetch_json=lambda url: (_ for _ in ()).throw(RuntimeError("offline")),
            download=lambda url, dest: None,
            which=lambda name: None,
            extract_run=subprocess.run,
        )
    assert not cache.exists()


def test_endfield_find_refuses_symlinked_parent_dir_2320(tmp_path: Path) -> None:
    outside = tmp_path / "outside" / "99.99"
    outside.mkdir(parents=True)
    (outside / "Games.exe").write_bytes(b"MZ")
    prefix = tmp_path / "prefix"
    pf = prefix / "drive_c" / "Program Files"
    pf.mkdir(parents=True)
    (pf / "GRYPHLINK").symlink_to(outside.parent, target_is_directory=True)

    assert endfield_shim.find_games_exe(prefix) is None


def test_endfield_ensure_files_refuses_symlinked_stage_dir_2320(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    shim_dir = data_dir / "shim"
    shim_dir.mkdir(parents=True)
    source = tmp_path / "suspend_start.c"
    source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    (shim_dir / "suspend_start.exe").write_bytes(b"MZ-SHIM")
    (shim_dir / "suspend_start.exe.src-sha256").write_text(digest + "\n", encoding="ascii")
    (shim_dir / "Games.exe").write_bytes(b"MZ-GAMES")

    outside = tmp_path / "outside-dir"
    outside.mkdir()
    prefix = tmp_path / "prefix"
    nadare_dir = prefix / "drive_c" / "Games" / ".nadare"
    nadare_dir.mkdir(parents=True)
    (nadare_dir / "endfield-shim").symlink_to(outside, target_is_directory=True)

    with pytest.raises(endfield_shim.ShimError):
        endfield_shim.ensure_files(prefix, data_dir=data_dir, source=source)
    assert list(outside.iterdir()) == []


def test_endfield_ensure_files_replaces_symlinked_staged_file_2320(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    shim_dir = data_dir / "shim"
    shim_dir.mkdir(parents=True)
    source = tmp_path / "suspend_start.c"
    source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    (shim_dir / "suspend_start.exe").write_bytes(b"MZ-SHIM")
    (shim_dir / "suspend_start.exe.src-sha256").write_text(digest + "\n", encoding="ascii")
    (shim_dir / "Games.exe").write_bytes(b"MZ-GAMES")

    outside_file = tmp_path / "outside-target.txt"
    outside_file.write_text("KEEP-ME", encoding="utf-8")
    prefix = tmp_path / "prefix"
    stage = prefix / "drive_c" / "Games" / ".nadare" / "endfield-shim"
    stage.mkdir(parents=True)
    (stage / "Games.exe").symlink_to(outside_file)

    files = endfield_shim.ensure_files(prefix, data_dir=data_dir, source=source)
    assert not files.games.is_symlink()
    assert files.games.read_bytes() == b"MZ-GAMES"
    assert outside_file.read_text(encoding="utf-8") == "KEEP-ME"


# ---------------------------------------------------------------------------
# #2321: strinova_launcher refuses symlinked dirs and planted links in payload
# ---------------------------------------------------------------------------


def _fake_strinova_installer(tmp_path: Path, data_dir: Path) -> tuple[Path, callable]:
    cache = data_dir / "strinova" / "Strinova_Launcher_setup.exe"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"fake-installer")

    def fake_run(argv, **kwargs):
        outdir = Path(next(a[2:] for a in argv if a.startswith("-o")))
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / strinova_launcher.LAUNCHER_EXE).write_bytes(b"MZ-LAUNCHER")
        sub = outdir / "resources"
        sub.mkdir(exist_ok=True)
        (sub / "app.pak").write_bytes(b"PAK-DATA")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return cache, fake_run


def test_strinova_refuses_symlinked_launcher_dir_2321(tmp_path: Path, monkeypatch) -> None:
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (prefix / "drive_c" / "Strinova").symlink_to(outside, target_is_directory=True)
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    data_dir = tmp_path / "data"
    cache, fake_run = _fake_strinova_installer(tmp_path, data_dir)
    monkeypatch.setattr(strinova_launcher, "_fetch_installer", lambda dest, dl, cancel: cache)

    with pytest.raises(strinova_launcher.StrinovaLauncherError):
        strinova_launcher.ensure_launcher(
            prefix,
            game_dir,
            version="1.0.0",
            data_dir=data_dir,
            which=lambda name: "/usr/bin/7z",
            run=fake_run,
        )
    assert list(outside.iterdir()) == []


def test_strinova_stage_dir_symlink_not_followed_2321(tmp_path: Path, monkeypatch) -> None:
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    outside = tmp_path / "outside-stage"
    outside.mkdir()
    (prefix / "drive_c" / strinova_launcher._STAGE_DIR).symlink_to(
        outside, target_is_directory=True
    )
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    data_dir = tmp_path / "data"
    cache, fake_run = _fake_strinova_installer(tmp_path, data_dir)
    monkeypatch.setattr(strinova_launcher, "_fetch_installer", lambda dest, dl, cancel: cache)

    got = strinova_launcher.ensure_launcher(
        prefix,
        game_dir,
        version="1.0.0",
        data_dir=data_dir,
        which=lambda name: "/usr/bin/7z",
        run=fake_run,
    )
    assert got.is_file()
    assert list(outside.iterdir()) == []


def test_strinova_copy_payload_refuses_planted_symlink_in_subdir_2321(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "resources").mkdir(parents=True)
    (src / "resources" / "app.pak").write_bytes(b"NEW-DATA")
    (src / strinova_launcher.LAUNCHER_EXE).write_bytes(b"MZ")

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("KEEP-ME", encoding="utf-8")
    dest = tmp_path / "dest"
    (dest / "resources").mkdir(parents=True)
    (dest / "resources" / "app.pak").symlink_to(outside_file)

    with pytest.raises(strinova_launcher.StrinovaLauncherError):
        strinova_launcher._copy_payload(src, dest)
    assert outside_file.read_text(encoding="utf-8") == "KEEP-ME"
    assert not (dest / strinova_launcher.LAUNCHER_EXE).exists()


def test_strinova_merge_config_refuses_symlinked_parent_dir_2321(tmp_path: Path) -> None:
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    (prefix / "drive_c" / "Strinova").symlink_to(outside, target_is_directory=True)

    with pytest.raises(strinova_launcher.StrinovaLauncherError):
        strinova_launcher._merge_config(
            strinova_launcher.config_path(prefix), "1.0.0", verified=True
        )
    assert not (outside / "config.ini").exists()


def test_strinova_refuses_symlinked_drive_c_and_nested_subdir_2321(
    tmp_path: Path, monkeypatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    (prefix / "drive_c").symlink_to(outside, target_is_directory=True)
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    data_dir = tmp_path / "data"
    cache, fake_run = _fake_strinova_installer(tmp_path, data_dir)
    monkeypatch.setattr(strinova_launcher, "_fetch_installer", lambda dest, dl, cancel: cache)

    with pytest.raises(strinova_launcher.StrinovaLauncherError):
        strinova_launcher.ensure_launcher(
            prefix,
            game_dir,
            version="1.0.0",
            data_dir=data_dir,
            which=lambda name: "/usr/bin/7z",
            run=fake_run,
        )
    assert list(outside.iterdir()) == []

    # Planted symlinked subdirectory inside an existing Strinova subdir is refused.
    src = tmp_path / "src"
    (src / "resources" / "nested").mkdir(parents=True)
    (src / "resources" / "nested" / "file.bin").write_bytes(b"DATA")
    (src / strinova_launcher.LAUNCHER_EXE).write_bytes(b"MZ")
    dest = tmp_path / "dest"
    (dest / "resources").mkdir(parents=True)
    (dest / "resources" / "nested").symlink_to(outside, target_is_directory=True)
    with pytest.raises(strinova_launcher.StrinovaLauncherError):
        strinova_launcher._copy_payload(src, dest)
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------------------
# #2357: prefix tools start no link relay inside the Sandbox (mutant M10)
# ---------------------------------------------------------------------------


def _prefix_tool_backend(tmp_path: Path, monkeypatch):
    backend = direct.MongilBackend(make_context(tmp_path, "direct-mongil", {"secure_mode": True}))
    backend.prefix().mkdir(parents=True, exist_ok=True)
    relays: list[object] = []
    monkeypatch.setattr(
        backend, "_start_link_relay", lambda *a, **kw: relays.append(a) or tmp_path / "pipe"
    )
    return backend, relays


def test_wrap_prefix_run_starts_no_link_relay_bwrap_2357(tmp_path: Path, monkeypatch) -> None:
    backend, relays = _prefix_tool_backend(tmp_path, monkeypatch)
    fake_bwrap = write_exe(tmp_path / "bin" / "bwrap")
    monkeypatch.setattr(core_sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(
        gamesandbox, "locate", lambda: gamesandbox.Located(str(fake_bwrap), found=True)
    )
    seen: list[dict] = []
    monkeypatch.setattr(
        gamesandbox, "wrap", lambda argv, env, **kw: seen.append(kw) or (["bwrap", *argv], env)
    )

    backend._wrap_prefix_run(["/usr/bin/wine", "regedit"], {}, ["regedit"])

    assert relays == []
    assert seen and seen[0]["link_pipe"] is None


def test_wrap_prefix_run_starts_no_link_relay_flatpak_2357(tmp_path: Path, monkeypatch) -> None:
    backend, relays = _prefix_tool_backend(tmp_path, monkeypatch)
    monkeypatch.setattr(core_sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(gamesandbox, "_flatpak_spawn", lambda: "/usr/bin/flatpak-spawn")
    monkeypatch.setattr(backend, "_steam_runtime_tree", lambda argv, thing: None)
    seen: list[dict] = []
    monkeypatch.setattr(
        gamesandbox,
        "wrap_flatpak",
        lambda argv, env, **kw: seen.append(kw) or (["flatpak-spawn", *argv], env),
    )

    backend._wrap_prefix_run(["/usr/bin/wine", "regedit"], {}, ["regedit"])

    assert relays == []
    assert seen and seen[0]["link_pipe"] is None
