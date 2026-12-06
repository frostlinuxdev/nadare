# SPDX-License-Identifier: GPL-3.0-or-later
"""Regression tests for osu!(lazer) install, launch, process tracking, and UI fixes (#2127)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context

from nadare.backends import native, wine
from nadare.core import (
    artindex,
    backends,
    execmount,
    flatpakgl,
    launchenv,
    paths,
    sandbox,
    sources,
)
from nadare.core.backends import BackendError
from nadare.core.events import Cancel, Cancelled
from nadare.core.sources import osu as osu_source

STABLE = "2026.1117.0-lazer"
STABLE_SHA = "4ebbcb5b581c036f16785500af5c8d13ad1e6d93196fd36be8f245c2a0ea1d2d"
STABLE_SIZE = 191367672
STABLE_URL = f"https://github.com/ppy/osu/releases/download/{STABLE}/osu.AppImage"


def _make_osu(tmp_path: Path, profile: dict | None = None):
    data = {"install_dir": str(tmp_path / "game" / "install")}
    if profile:
        data.update(profile)
    ctx = make_context(tmp_path, "native-osu", data)
    return backends.get("native-osu")(ctx)


def _install_fake_appimage(osu, *, executable: bool = True, content: bytes = b"#!fake\n") -> Path:
    path = osu.appimage()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755 if executable else 0o644)
    return path


def _proc_entry(root: Path, pid: int, argv: list[str], env: dict[str, str]) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"\0".join(item.encode() for item in argv) + b"\0")
    (entry / "environ").write_bytes(
        b"".join(f"{key}={value}".encode() + b"\0" for key, value in env.items())
    )


@pytest.fixture
def fake_proc(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    root.mkdir()
    real_scan = wine.scan_pids
    monkeypatch.setattr(wine, "_own_pid", lambda: -1)
    scan = lambda query: real_scan(query, proc_root=root)  # noqa: E731
    monkeypatch.setattr(wine, "scan_pids", scan)
    monkeypatch.setattr("nadare.backends.native.scan_pids", scan)
    return root


# ---- Item 1: FUSE / APPIMAGE_EXTRACT_AND_RUN ----------------------------------------------
def test_launchenv_preserves_appimage_extract_and_run():
    """The player's own APPIMAGE_EXTRACT_AND_RUN survives launchenv filtering (#2127)."""
    env = launchenv.inherit({"PATH": "/usr/bin", "APPIMAGE_EXTRACT_AND_RUN": "1"})
    assert env.get("APPIMAGE_EXTRACT_AND_RUN") == "1"


def test_launch_sets_extract_and_run_when_dev_fuse_is_missing(tmp_path, monkeypatch):
    """Without /dev/fuse on the host, osu! gets APPIMAGE_EXTRACT_AND_RUN=1 automatically (#2127)."""
    osu = _make_osu(tmp_path)
    _install_fake_appimage(osu)
    seen: dict = {}

    def fake_stream(argv, env, **kwargs):
        seen["env"] = dict(env)
        return 0

    monkeypatch.delenv("APPIMAGE_EXTRACT_AND_RUN", raising=False)
    monkeypatch.setattr(native, "stream", fake_stream)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "_FUSE_DEVICE", tmp_path / "no-such-fuse")

    assert osu.launch() == 0
    assert seen["env"].get("APPIMAGE_EXTRACT_AND_RUN") == "1"


def test_launch_keeps_users_appimage_extract_and_run_when_fuse_exists(tmp_path, monkeypatch):
    """A user-supplied APPIMAGE_EXTRACT_AND_RUN reaches osu! even when /dev/fuse exists (#2127)."""
    osu = _make_osu(tmp_path)
    _install_fake_appimage(osu)
    fuse = tmp_path / "fuse"
    fuse.write_text("", encoding="utf-8")
    seen: dict = {}

    def fake_stream(argv, env, **kwargs):
        seen["env"] = dict(env)
        return 0

    monkeypatch.setenv("APPIMAGE_EXTRACT_AND_RUN", "1")
    monkeypatch.setattr(native, "stream", fake_stream)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "_FUSE_DEVICE", fuse)

    assert osu.launch() == 0
    assert seen["env"].get("APPIMAGE_EXTRACT_AND_RUN") == "1"


def test_launch_raises_plain_fuse_error_on_quick_fuse_failure(tmp_path, monkeypatch):
    """If the AppImage exits quickly with a FUSE error, raise BackendError naming FUSE (#2127)."""
    osu = _make_osu(tmp_path)
    _install_fake_appimage(osu)
    fuse = tmp_path / "fuse"
    fuse.write_text("", encoding="utf-8")
    calls = 0

    def fake_stream(argv, env, **kwargs):
        nonlocal calls
        calls += 1
        kwargs["on_line"]("Cannot mount AppImage, please check your FUSE setup.")
        return 127

    monkeypatch.delenv("APPIMAGE_EXTRACT_AND_RUN", raising=False)
    monkeypatch.setattr(native, "stream", fake_stream)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "_FUSE_DEVICE", fuse)

    with pytest.raises(BackendError, match="FUSE"):
        osu.launch()
    assert calls == 1, "must not retry in a loop"


# ---- Item 2: Flatpak guard_launch & host_argv ---------------------------------------------
def test_flatpakgl_guard_launch_does_not_block_native_osu(monkeypatch):
    """Native games run on the host via flatpak-spawn, not Flatpak GL extensions (#2127)."""
    monkeypatch.setattr(
        flatpakgl,
        "problem",
        lambda: SimpleNamespace(ok=False, summary="Missing NVIDIA Flatpak extension"),
    )
    flatpakgl.guard_launch(SimpleNamespace(kind="native-osu"))


def test_launch_in_flatpak_passes_cwd_and_explicit_overrides_without_xdg_leak(
    tmp_path, monkeypatch
):
    """Under Flatpak, host_argv gets cwd and explicit env overrides, no sandbox XDG_* (#2127)."""
    osu = _make_osu(
        tmp_path,
        {
            "extra_env": {
                "SDL_VIDEODRIVER": "wayland",
                "APPIMAGE_EXTRACT_AND_RUN": "1",
            }
        },
    )
    path = _install_fake_appimage(osu)
    seen: dict = {}

    def fake_stream(argv, env, **kwargs):
        seen["argv"] = list(argv)
        return 0

    monkeypatch.setenv("XDG_DATA_HOME", "/home/user/.var/app/io.github.frostlinuxdev.Nadare/data")
    monkeypatch.setenv(
        "XDG_CONFIG_HOME", "/home/user/.var/app/io.github.frostlinuxdev.Nadare/config"
    )
    monkeypatch.delenv("SDL_VIDEODRIVER", raising=False)
    monkeypatch.delenv("APPIMAGE_EXTRACT_AND_RUN", raising=False)
    monkeypatch.setattr(native, "stream", fake_stream)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)

    assert osu.launch() == 0
    argv = seen["argv"]
    assert argv[:2] == ["flatpak-spawn", "--host"]
    assert f"--directory={path.parent}" in argv
    assert "--env=SDL_VIDEODRIVER=wayland" in argv
    assert "--env=APPIMAGE_EXTRACT_AND_RUN=1" in argv
    assert not any(part.startswith("--env=XDG_") for part in argv)
    assert argv[-1] == str(path)


def test_version_extract_in_flatpak_passes_cwd_to_host_argv(tmp_path, monkeypatch):
    """Under Flatpak, --appimage-extract passes --directory=<scratch> to flatpak-spawn (#2127)."""
    osu = _make_osu(tmp_path)
    path = _install_fake_appimage(osu)
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["cwd"] = kwargs.get("cwd")
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(native.subprocess, "run", fake_run)

    native._read_appimage_version(path, osu.install_dir())
    assert seen["argv"][:2] == ["flatpak-spawn", "--host"]
    assert f"--directory={seen['cwd']}" in seen["argv"]


# ---- Item 3: profile extra_env on launch --------------------------------------------------
def test_launch_applies_profile_extra_env(tmp_path, monkeypatch):
    """Profile extra_env variables reach osu! on launch (#2127)."""
    osu = _make_osu(
        tmp_path,
        {"extra_env": {"SDL_VIDEODRIVER": "wayland", "MANGOHUD": "1"}},
    )
    _install_fake_appimage(osu)
    seen: dict = {}

    def fake_stream(argv, env, **kwargs):
        seen["env"] = dict(env)
        return 0

    monkeypatch.setattr(native, "stream", fake_stream)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)

    assert osu.launch() == 0
    assert seen["env"]["SDL_VIDEODRIVER"] == "wayland"
    assert seen["env"]["MANGOHUD"] == "1"


# ---- Items 4 & 5: ProcessQuery symlink APPIMAGE and false-positive guards -----------------
def test_process_match_follows_symlinked_install_dir(tmp_path, fake_proc):
    """APPIMAGE holds realpath(argv[0]); matching must follow symlinks (#2127)."""
    real_dir = tmp_path / "real_drive" / "osu" / "install"
    real_dir.mkdir(parents=True)
    real_appimage = real_dir / "osu.AppImage"
    real_appimage.write_bytes(b"#!fake\n")
    real_appimage.chmod(0o755)

    link_parent = tmp_path / "Games"
    link_parent.symlink_to(tmp_path / "real_drive")
    osu = _make_osu(tmp_path, {"install_dir": str(link_parent / "osu" / "install")})

    _proc_entry(
        fake_proc,
        101,
        ["/tmp/.mount_osuXYZ/usr/bin/osu!"],
        {"APPIMAGE": str(real_appimage)},
    )
    assert osu.game_pids()() == [101]


def test_process_match_ignores_extract_helper_and_unrelated_commands(tmp_path, fake_proc):
    """Stop must never match --appimage-extract, sha256sum, or another osu! copy (#2127)."""
    osu = _make_osu(tmp_path)
    ours = str(_install_fake_appimage(osu))
    theirs = str(tmp_path / "other" / "osu.AppImage")

    # Must NOT match:
    _proc_entry(fake_proc, 10, [ours, "--appimage-extract", "usr/bin/sq.version"], {})
    _proc_entry(
        fake_proc,
        11,
        [
            "flatpak-spawn",
            "--host",
            "--directory=/tmp/x",
            ours,
            "--appimage-extract",
            "usr/bin/sq.version",
        ],
        {},
    )
    _proc_entry(fake_proc, 12, ["sha256sum", ours], {})
    _proc_entry(fake_proc, 13, ["cp", ours, "/tmp/backup"], {})
    _proc_entry(fake_proc, 14, [theirs], {})
    _proc_entry(fake_proc, 15, ["/tmp/.mount_osuAAA/usr/bin/osu!"], {"APPIMAGE": theirs})
    assert osu.game_pids()() == []

    # MUST match:
    _proc_entry(fake_proc, 20, [ours], {})
    _proc_entry(fake_proc, 21, ["/tmp/.mount_osuBBB/usr/bin/osu!"], {"APPIMAGE": ours})
    _proc_entry(
        fake_proc,
        22,
        ["flatpak-spawn", "--host", f"--directory={osu.install_dir()}", ours],
        {},
    )
    assert sorted(osu.game_pids()()) == [20, 21, 22]


# ---- Item 7: installed_version() cache ----------------------------------------------------
def test_installed_version_does_not_cache_failed_read_and_keys_on_ctime(tmp_path, monkeypatch):
    """A failed version read is not cached; the key has ctime, so a chmod refreshes it (#2127)."""
    osu = _make_osu(tmp_path)
    path = _install_fake_appimage(osu)
    answers = iter([None, STABLE])
    calls = 0

    def fake_read(appimage, workdir):
        nonlocal calls
        calls += 1
        return next(answers)

    monkeypatch.setattr(native, "_read_appimage_version", fake_read)

    assert osu.installed_version() is None
    assert not osu._version_cache().exists(), "failed read must not be cached"

    assert osu.installed_version() == STABLE
    assert calls == 2
    saved = json.loads(osu._version_cache().read_text(encoding="utf-8"))
    info = path.stat()
    assert saved["key"] == [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    assert saved["version"] == STABLE

    # Cached hit does not re-extract.
    assert osu.installed_version() == STABLE
    assert calls == 2


# ---- Item 8: fetch_cancel and Cancelled propagation ---------------------------------------
def test_resolve_propagates_cancelled_even_with_stale_cache(tmp_path, monkeypatch):
    """Cancelling a release lookup must raise Cancelled instead of using stale cache (#2127)."""
    cache_file = paths.cache_dir() / osu_source.CACHE_NAME
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps(
            {
                "ok_at": 0.0,
                "version": STABLE,
                "url": STABLE_URL,
                "size": STABLE_SIZE,
                "sha256": STABLE_SHA,
            }
        ),
        encoding="utf-8",
    )

    def cancelled_fetch(url, headers):
        raise Cancelled("cancelled")

    with pytest.raises(Cancelled):
        osu_source.resolve(fetch=cancelled_fetch, now=10_000.0)


def test_install_binds_fetch_cancel_around_resolve(tmp_path, monkeypatch):
    """OsuBackend.install() binds sources.fetch_cancel(self.ctx.cancel) around resolve() (#2127)."""
    osu = _make_osu(tmp_path)
    seen_cancel: list[Cancel | None] = []

    def fake_resolve():
        seen_cancel.append(sources._fetch_cancel.get())
        raise Cancelled("stop")

    monkeypatch.setattr(osu_source, "resolve", fake_resolve)
    monkeypatch.setattr(native, "scan_pids", lambda *a, **k: [])

    with pytest.raises(Cancelled):
        osu.install()
    assert seen_cancel == [osu.ctx.cancel]


# ---- Item 9: _cached_release() validation -------------------------------------------------
@pytest.mark.parametrize(
    "bad_fields",
    [
        {"sha256": ""},
        {"sha256": "not-a-hex-digest"},
        {"url": "https://evil.example/osu.AppImage"},
        {"size": 0},
        {"size": -5},
        {"size": True},
        {"version": "2026.1117.0-tachyon"},
    ],
)
def test_cached_release_rejects_invalid_entries(bad_fields):
    """Damaged or tampered cache entries are rejected like fresh API answers (#2127)."""
    entry = {
        "ok_at": 1000.0,
        "version": STABLE,
        "url": STABLE_URL,
        "size": STABLE_SIZE,
        "sha256": STABLE_SHA,
        **bad_fields,
    }
    assert osu_source._cached_release(entry) is None


# ---- Item 10: per_page=30 -----------------------------------------------------------------
def test_releases_url_requests_30_per_page():
    """Fetching 30 releases avoids missing -lazer behind a run of -tachyon prereleases (#2127)."""
    assert "per_page=30" in osu_source.RELEASES_URL


# ---- Item 11: refuse install while running ------------------------------------------------
def test_install_refuses_while_osu_is_running(tmp_path, monkeypatch):
    """Installing while Nadare's osu! runs raises BackendError before resolve (#2127)."""
    osu = _make_osu(tmp_path)
    resolved = False

    def fail_if_called():
        nonlocal resolved
        resolved = True
        raise AssertionError("resolve should not run while osu! is running")

    monkeypatch.setattr(native, "scan_pids", lambda *a, **k: [4242])
    monkeypatch.setattr(osu_source, "resolve", fail_if_called)

    with pytest.raises(BackendError, match="running"):
        osu.install()
    assert not resolved


# ---- Item 12: artwork host allowlist & supports_hero --------------------------------------
def test_native_osu_is_wired_into_artindex_and_supports_hero():
    """native-osu has official ppy hosts in artindex.ALLOWED_HOSTS and supports_hero (#2127)."""
    assert "native-osu" in artindex.ALLOWED_HOSTS
    assert any(host.endswith("ppy.sh") for host in artindex.ALLOWED_HOSTS["native-osu"])
    assert backends.supports_hero("native-osu") is True


# ---- Item 13: Settings restore_defaults hidden for native-osu -----------------------------
def test_settings_hides_restore_defaults_for_native_osu(tmp_path):
    """native-osu has only install_dir (in Game files), so Restore defaults stays hidden (#2127)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    from nadare.core.config import Config
    from nadare.gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("osu", backend="native-osu", title="osu!", install_dir=str(tmp_path / "osu"))
    cfg.save()
    page = SettingsPage()
    try:
        page.load(cfg, "osu")
        assert not page.restore_defaults.isVisibleTo(page.tabs.widget(1))
    finally:
        page.deleteLater()
        app.processEvents()


# ---- Item 14: execmount.message() wording -------------------------------------------------
def test_execmount_message_does_not_blame_wine():
    """noexec refusal applies to native games too, not only Wine (#2127)."""
    text = execmount.message("/mnt/games")
    assert "Wine" not in text
    assert "noexec" in text and "programs starting from it" in text


# ---- Item 15: non-executable osu.AppImage on launch ---------------------------------------
def test_launch_refuses_non_executable_appimage_with_clear_error(tmp_path):
    """A non-executable osu.AppImage raises a clear BackendError before spawning (#2127)."""
    osu = _make_osu(tmp_path)
    _install_fake_appimage(osu, executable=False)
    with pytest.raises(BackendError, match="not executable"):
        osu.launch()


# ---- Item 16: verify after in-place self-update & wizard reuse ----------------------------
def test_verify_passes_after_in_place_self_update(tmp_path):
    """Replacing osu.AppImage in place (new size/inode) still verifies as healthy (#2127)."""
    osu = _make_osu(tmp_path)
    path = _install_fake_appimage(osu, content=b"#!v1\n")
    assert osu.verify()["verified"] is True

    # Simulate Velopack atomic replacement with different size and inode.
    replacement = path.with_name("osu.AppImage.new")
    replacement.write_bytes(b"#!v2-updated-payload-longer\n")
    replacement.chmod(0o755)
    replacement.replace(path)

    assert osu.verify()["verified"] is True


def test_wizard_reuses_existing_osu_appimage_without_claiming_owned_trees(tmp_path):
    """Adding an existing folder containing osu.AppImage leaves owned_trees empty (#2127)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    from nadare.core.config import Config
    from nadare.gui import add_game

    app = QApplication.instance() or QApplication([])
    existing = tmp_path / "my-osu"
    existing.mkdir()
    (existing / "osu.AppImage").write_bytes(b"#!existing\n")

    cfg = Config.load(tmp_path / "config.json")
    dialog = add_game.AddGameDialog(cfg, kind="native-osu", data_root=tmp_path / "data")
    try:
        dialog.set_install_dir(existing)
        assert dialog.create_profile() == "osu"
        profile = cfg.profiles["osu"]
        assert Path(profile["install_dir"]) == existing
        assert profile.get("owned_trees", []) == []
    finally:
        dialog.deleteLater()
        app.processEvents()
