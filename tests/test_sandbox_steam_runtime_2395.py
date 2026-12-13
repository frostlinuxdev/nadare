# SPDX-License-Identifier: GPL-3.0-or-later
"""Flatpak Sandbox in the Steam Runtime, opt-in (#2395).

The Flatpak Sandbox runs Proton directly on the Flatpak runtime. With the opt-in, Nadare first
prepares a Steam Runtime tree with pressure-vessel (``--only-prepare``) and starts the game in
the same sealed ``flatpak-spawn --sandbox`` with that tree as ``/usr`` and ``/app``, under
``pv-adverb``, with the graphics env worked out from the tree. Each launch prepares a new tree,
holds a read lock on it so the next prepare's cleanup leaves it alone, and checks that it starts
before the game is put in it; any failure falls back to the direct path.
"""

from __future__ import annotations

import fcntl
import os
import struct
import subprocess
from pathlib import Path

import pytest

from nadare.core import gamesandbox, steamrtbox

OV = steamrtbox.OV


@pytest.fixture(autouse=True)
def _own_state_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv(steamrtbox.ENV_SWITCH, raising=False)


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")


def _fake_tree(root: Path, *, nvidia: bool = True, i386: bool = True) -> Path:
    """A prepared tree as pressure-vessel leaves it, only the parts the env is derived from."""
    # As on disk (measured): <tree>/usr/lib/pressure-vessel/overrides, the tree being the new root.
    ov = root / "usr" / "lib" / "pressure-vessel" / "overrides"
    arches = ["x86_64-linux-gnu", *(["i386-linux-gnu"] if i386 else [])]
    for arch in arches:
        for sub in ("", "/aliases", "/dri", "/gbm"):
            (ov / "lib" / f"{arch}{sub}").mkdir(parents=True, exist_ok=True)
    _touch(ov / "share/vulkan/icd.d/radeon_icd.x86_64.json")
    _touch(ov / "share/vulkan/icd.d/0-i386-linux-gnu/radeon_icd.i686.json")
    _touch(ov / "share/glvnd/egl_vendor.d/50_mesa.json")
    if nvidia:
        _touch(ov / "share/egl/egl_external_platform.d/10_nvidia.json")
        _touch(ov / "share/egl/egl_external_platform.d/15_nvidia_gbm.json")
    (root / "usr" / ".ref").write_text("")
    if i386:
        (root / "app").mkdir(parents=True, exist_ok=True)
    return root


def _fake_runtime(base: Path) -> Path:
    runtime = base / "steamrt4"
    wrap = runtime / "pressure-vessel/bin/pressure-vessel-wrap"
    wrap.parent.mkdir(parents=True)
    wrap.write_text("#!/bin/sh\n")
    wrap.chmod(0o755)
    (runtime / "steamrt4_platform_4.0.20261110.268882").mkdir()
    return runtime


# ---- the switch -----------------------------------------------------------------------------


def test_off_unless_asked_for(monkeypatch):
    assert steamrtbox.wanted({}) is False
    assert steamrtbox.wanted({steamrtbox.CONFIG_KEY: True}) is True
    monkeypatch.setenv(steamrtbox.ENV_SWITCH, "1")
    assert steamrtbox.wanted({}) is True
    monkeypatch.setenv(steamrtbox.ENV_SWITCH, "0")
    assert steamrtbox.wanted({steamrtbox.CONFIG_KEY: True}) is False


# ---- finding the runtime and preparing a tree ---------------------------------------------------


def test_runtime_found_only_with_pressure_vessel_and_a_platform(tmp_path):
    assert steamrtbox.runtime_dir(tmp_path / "steamrt4") is None
    runtime = _fake_runtime(tmp_path)
    assert steamrtbox.runtime_dir(runtime) == runtime


def test_prepare_command_names_the_platform_and_a_var_dir_next_to_it(tmp_path):
    runtime = _fake_runtime(tmp_path)
    argv = steamrtbox.prepare_argv(runtime)
    assert argv[0] == str(runtime / "pressure-vessel/bin/pressure-vessel-wrap")
    for flag in (
        "--only-prepare",
        "--copy-runtime",
        "--runtime=steamrt4_platform_4.0.20261110.268882",
        f"--runtime-base={runtime}",
        f"--variable-dir={runtime / 'var'}",
        "--gc-runtimes",
    ):
        assert flag in argv, flag
    # Pointing --runtime at the platform's files/ copies a depot store instead (measured).
    assert not any(part.endswith("/files") for part in argv)


def _runner(runtime: Path, *, rc: int = 0, stderr: str = "", make: bool = True):
    def run(argv, **_kw):
        if make:
            _fake_tree(runtime / "var" / "tmp-NEW123")
        return subprocess.CompletedProcess(argv, rc, "", stderr)

    return run


def _locked_for_write(path: Path) -> bool:
    """Whether another open file holds a lock that stops a write lock (OFD, as pressure-vessel)."""
    fd = os.open(path, os.O_RDWR)
    try:
        probe = struct.pack("hhqqi", fcntl.F_WRLCK, 0, 0, 0, 0)
        got = fcntl.fcntl(fd, steamrtbox.F_OFD_GETLK, probe)
        return struct.unpack("hhqqi", got)[0] != fcntl.F_UNLCK
    finally:
        os.close(fd)


def test_prepare_returns_the_new_tree_locked(tmp_path):
    runtime = _fake_runtime(tmp_path)
    _fake_tree(runtime / "var" / "tmp-OLD000")
    tree = steamrtbox.prepare(runtime, run=_runner(runtime))
    try:
        assert tree.root == runtime / "var" / "tmp-NEW123"
        assert _locked_for_write(tree.root / "usr" / ".ref")
    finally:
        tree.release()
    assert not _locked_for_write(tree.root / "usr" / ".ref")


def test_a_failed_prepare_reports_pressure_vessels_error_line(tmp_path):
    runtime = _fake_runtime(tmp_path)
    err = (
        "pressure-vessel-wrap[1]: I: hello\npressure-vessel-wrap[1]: E: openat(x/.ref): Read-only\n"
    )
    with pytest.raises(steamrtbox.PrepareError, match="Read-only"):
        steamrtbox.prepare(runtime, run=_runner(runtime, rc=1, stderr=err, make=False))


def test_no_new_tree_is_a_failure(tmp_path):
    runtime = _fake_runtime(tmp_path)
    with pytest.raises(steamrtbox.PrepareError):
        steamrtbox.prepare(runtime, run=_runner(runtime, make=False))


# ---- the env the game needs ------------------------------------------------------------------


def test_env_is_derived_from_the_tree(tmp_path):
    env = steamrtbox.derive_env(_fake_tree(tmp_path / "t"))
    x64, x86 = f"{OV}/lib/x86_64-linux-gnu", f"{OV}/lib/i386-linux-gnu"
    assert env["LD_LIBRARY_PATH"] == f"{x64}:{x64}/aliases:{x86}:{x86}/aliases"
    assert env["LIBGL_DRIVERS_PATH"] == f"{x64}/dri:{x86}/dri"
    assert env["GBM_BACKENDS_PATH"] == f"{x64}/gbm:{x86}/gbm"
    icds = env["VK_ICD_FILENAMES"].split(":")
    assert f"{OV}/share/vulkan/icd.d/radeon_icd.x86_64.json" in icds
    assert f"{OV}/share/vulkan/icd.d/0-i386-linux-gnu/radeon_icd.i686.json" in icds
    assert env["VK_DRIVER_FILES"] == env["VK_ICD_FILENAMES"]
    assert env["__EGL_VENDOR_LIBRARY_FILENAMES"] == f"{OV}/share/glvnd/egl_vendor.d/50_mesa.json"
    assert env["PATH"] == "/usr/bin:/bin"


def test_nvidia_egl_platforms_are_listed(tmp_path):
    # pressure-vessel passes the NVIDIA EGL external platforms (Wayland, GBM, X11); measured on
    # an RTX 3060 with the 620 driver.
    env = steamrtbox.derive_env(_fake_tree(tmp_path / "t"))
    assert env["__EGL_EXTERNAL_PLATFORM_CONFIG_FILENAMES"] == ":".join(
        f"{OV}/share/egl/egl_external_platform.d/{name}"
        for name in ("10_nvidia.json", "15_nvidia_gbm.json")
    )
    plain = steamrtbox.derive_env(_fake_tree(tmp_path / "amd", nvidia=False))
    assert "__EGL_EXTERNAL_PLATFORM_CONFIG_FILENAMES" not in plain


def test_without_32_bit_parts_there_is_no_app_folder(tmp_path):
    tree = steamrtbox.Tree(_fake_tree(tmp_path / "t", i386=False))
    assert steamrtbox.spawn_flags(tree) == [f"--usr-path={tree.root / 'usr'}", "--app-path="]
    env = steamrtbox.derive_env(tree.root)
    assert "i386" not in env["LD_LIBRARY_PATH"]


# ---- ready(): prepare + smoke test, or a reason ----------------------------------------------


def test_ready_checks_the_tree_starts(tmp_path):
    runtime = _fake_runtime(tmp_path)
    seen: list[list[str]] = []
    prepare_run = _runner(runtime)

    def run(argv, **kw):
        seen.append(list(argv))
        if argv[0].endswith("pressure-vessel-wrap"):
            return prepare_run(argv, **kw)
        return subprocess.CompletedProcess(argv, 0, "", "")

    tree, why = steamrtbox.ready(runtime, spawn="flatpak-spawn", run=run)
    try:
        assert why is None and tree is not None
        smoke = seen[-1]
        assert smoke[0] == "flatpak-spawn" and "--sandbox" in smoke
        assert f"--usr-path={tree.root / 'usr'}" in smoke
        assert smoke[-1] == "/usr/bin/true"
        assert any(part.startswith("--env=LD_LIBRARY_PATH=") for part in smoke)
    finally:
        tree.release()


def test_a_failed_smoke_test_gives_a_reason_and_unlocks(tmp_path):
    runtime = _fake_runtime(tmp_path)
    prepare_run = _runner(runtime)

    def run(argv, **kw):
        if argv[0].endswith("pressure-vessel-wrap"):
            return prepare_run(argv, **kw)
        return subprocess.CompletedProcess(argv, 127, "", "libc.so.6: cannot open")

    tree, why = steamrtbox.ready(runtime, spawn="flatpak-spawn", run=run)
    assert tree is None and why and "127" in why
    assert not _locked_for_write(runtime / "var" / "tmp-NEW123" / "usr" / ".ref")


def test_no_runtime_gives_a_reason(tmp_path):
    tree, why = steamrtbox.ready(None, spawn="flatpak-spawn")
    assert tree is None and why


# ---- the sealed spawn -------------------------------------------------------------------------


@pytest.fixture
def layout(tmp_path):
    home = tmp_path / "home" / "user"
    prefix = tmp_path / "games" / "x" / "prefix"
    game = tmp_path / "games" / "x" / "game"
    runner = tmp_path / "runners" / "GE-Proton"
    envdir = tmp_path / "run"
    for folder in (home, prefix, game, runner / "files" / "bin", envdir):
        folder.mkdir(parents=True)
    (runner / "files" / "bin" / "wineserver").write_text("")
    env = {
        "HOME": str(home),
        "PATH": "/app/bin:/usr/bin:/bin",
        "LD_LIBRARY_PATH": "/app/lib/proton-libs/x86_64",
        "XDG_CACHE_HOME": str(home / "cache"),
    }
    return {
        "home": home,
        "prefix": prefix,
        "game": game,
        "runner": runner,
        "envdir": envdir,
        "env": env,
        "tree": steamrtbox.Tree(_fake_tree(tmp_path / "tree")),
    }


def _wrap(layout, **kw):
    return gamesandbox.wrap_flatpak(
        [str(layout["runner"] / "proton"), "waitforexitandrun", "Game.exe"],
        layout["env"],
        prefix=layout["prefix"],
        install_dir=layout["game"],
        runner_dir=layout["runner"],
        home=layout["home"],
        env_dir=layout["envdir"],
        **kw,
    )


def _child_env(argv) -> dict[str, str]:
    path = Path(argv[argv.index("nadare-sandbox") + 1])
    raw = path.read_bytes().split(b"\0")
    return dict(item.decode().split("=", 1) for item in raw if item)


def test_the_game_runs_in_the_tree_under_pv_adverb(layout):
    argv, _env = _wrap(layout, steam_runtime=layout["tree"])
    start = argv.index("flatpak-spawn")
    end = argv.index("--", start)
    spawn, child = argv[start + 1 : end], argv[end + 1 :]
    tree = layout["tree"].root
    assert "--sandbox" in spawn
    assert f"--usr-path={tree / 'usr'}" in spawn
    assert f"--app-path={tree / 'app'}" in spawn
    adverb = next(i for i, part in enumerate(child) if part.endswith("/pv-adverb"))
    assert "--lock-file=/usr/.ref" in child[adverb:]
    assert "--regenerate-ld.so-cache" in child[adverb:]
    rest = child[child.index("--", adverb) + 1 :]
    # Nadare still waits for Wine's server, now inside the runtime.
    assert rest[:4] == ["/bin/sh", "-c", gamesandbox._WAIT_FOR_WINE, "nadare-wait"]
    assert rest[-2:] == ["waitforexitandrun", "Game.exe"]


def test_the_childs_env_comes_from_the_tree(layout):
    argv, _env = _wrap(layout, steam_runtime=layout["tree"])
    env = _child_env(argv)
    assert env["LD_LIBRARY_PATH"].startswith(f"{OV}/lib/x86_64-linux-gnu")
    assert "proton-libs" not in env["LD_LIBRARY_PATH"]
    assert env["PATH"] == "/usr/bin:/bin"
    assert "__EGL_EXTERNAL_PLATFORM_CONFIG_FILENAMES" in env


def test_without_the_runtime_nothing_changes(layout):
    argv, _env = _wrap(layout)
    assert not any(part.startswith("--usr-path") for part in argv)
    assert not any(part.endswith("/pv-adverb") for part in argv)
    assert _child_env(argv)["LD_LIBRARY_PATH"] == "/app/lib/proton-libs/x86_64"


# ---- the launch path ------------------------------------------------------------------------


class _Fake:
    """Enough of a backend for ``SandboxMixin._steam_runtime_tree``."""

    def __init__(self, data):
        from types import SimpleNamespace

        self.ctx = SimpleNamespace(config=SimpleNamespace(data=data))
        self.lines: list[str] = []

    def info(self, message, **_data):
        self.lines.append(message)


def _pick(fake, argv):
    from nadare.core.sandboxed import SandboxMixin

    return SandboxMixin._steam_runtime_tree(fake, argv, "this game")


PROTON = ["/r/GE-Proton/proton", "waitforexitandrun", "Game.exe"]


def test_off_means_no_prepare(monkeypatch):
    monkeypatch.setattr(steamrtbox, "ready", lambda *a, **k: pytest.fail("prepared"))
    assert _pick(_Fake({}), PROTON) is None


def test_a_failure_plays_without_it_and_says_so(monkeypatch):
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: None)
    monkeypatch.setattr(steamrtbox, "fetch_runtime", lambda **k: None)  # #2399
    fake = _Fake({steamrtbox.CONFIG_KEY: True})
    assert _pick(fake, PROTON) is None
    assert any("Steam Runtime could not be used" in line for line in fake.lines)


def test_only_a_plain_proton_command_gets_the_tree(monkeypatch, tmp_path):
    tree = steamrtbox.Tree(tmp_path)
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(steamrtbox, "ready", lambda *a, **k: (tree, None))
    fake = _Fake({steamrtbox.CONFIG_KEY: True})
    assert _pick(fake, PROTON) is tree
    assert _pick(fake, ["mangohud", *PROTON]) is None


def test_a_tree_without_host_libraries_is_refused_before_spawning(tmp_path):
    root = tmp_path / "empty"
    (root / "usr").mkdir(parents=True)
    called = []
    why = steamrtbox.smoke(
        steamrtbox.Tree(root), "flatpak-spawn", run=lambda *a, **k: called.append(a)
    )
    assert why and "no host libraries" in why
    assert not called
