# SPDX-License-Identifier: GPL-3.0-or-later
"""A linked path is shown at its written place only when its target is already in the Sandbox.

``alias`` puts a bound folder back at the path the game was told (``~/Games`` -> another disk).
It must never add something ``_bind_target`` refused: a link to the home folder would bring the
whole home back (found by an adversarial pass on b28).
"""

from __future__ import annotations

from pathlib import Path

from nadare.core import gamesandbox


def _binds(argv: list[str]) -> list[tuple[str, str, str]]:
    out = []
    for i, arg in enumerate(argv):
        if arg in ("--bind", "--ro-bind", "--bind-try", "--ro-bind-try"):
            out.append((arg, argv[i + 1], argv[i + 2]))
    return out


def _sources(argv: list[str]) -> list[Path]:
    return [Path(src).resolve() for _flag, src, _dst in _binds(argv)]


def _home_with_prefix(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("secret")
    prefix = tmp_path / "games" / "g1" / "prefix"
    prefix.mkdir(parents=True)
    return home, prefix


def test_an_xauthority_link_to_the_home_does_not_bring_the_home_back(tmp_path) -> None:
    home, prefix = _home_with_prefix(tmp_path)
    link = home / ".Xauthority"
    link.symlink_to(home)
    argv, _env = gamesandbox.wrap(
        ["/usr/bin/true"], {"XAUTHORITY": str(link)}, prefix=prefix, home=home
    )
    assert home.resolve() not in _sources(argv)


def test_a_umu_folder_linked_to_the_home_does_not_bring_the_home_back(tmp_path) -> None:
    home, prefix = _home_with_prefix(tmp_path)
    share = home / ".local" / "share"
    share.mkdir(parents=True)
    (share / "umu").symlink_to(home)
    argv, _env = gamesandbox.wrap(
        ["/usr/bin/true"], {"XDG_DATA_HOME": str(share)}, prefix=prefix, home=home
    )
    assert home.resolve() not in _sources(argv)


def test_a_linked_prefix_is_still_shown_at_its_written_path(tmp_path) -> None:
    home = tmp_path / "home"
    disk = tmp_path / "disk" / "prefix"
    disk.mkdir(parents=True)
    written = home / "Games" / "prefix"
    written.parent.mkdir(parents=True)
    written.symlink_to(disk)
    argv, _env = gamesandbox.wrap(["/usr/bin/true"], {}, prefix=written, home=home)
    assert ("--bind", str(disk), str(written)) in _binds(argv)


def test_a_linked_xauthority_file_is_still_shown_at_its_written_path(tmp_path) -> None:
    home, prefix = _home_with_prefix(tmp_path)
    runtime = tmp_path / "run"
    runtime.mkdir()
    cookie = runtime / "xauth_abc"
    cookie.write_text("cookie")
    link = home / ".Xauthority"
    link.symlink_to(cookie)
    argv, _env = gamesandbox.wrap(
        ["/usr/bin/true"], {"XAUTHORITY": str(link)}, prefix=prefix, home=home
    )
    assert ("--ro-bind", str(cookie), str(link)) in _binds(argv)


def test_x11_default_authority_only_when_unset(tmp_path):
    home, prefix = _home_with_prefix(tmp_path)
    default = home / ".Xauthority"
    default.touch()
    env = {"DISPLAY": ":0"}
    argv, _ = gamesandbox.wrap(["true"], env, prefix=prefix, home=home)
    assert ("--ro-bind", str(default), str(default)) in _binds(argv)
    env["XAUTHORITY"] = str(home / "missing")
    argv, _ = gamesandbox.wrap(["true"], env, prefix=prefix, home=home)
    assert default not in _sources(argv)


def test_atomic_linked_game_and_prefix_in_masked_roots(tmp_path, monkeypatch):
    # The system links survive the mask. Only the inner personal links disappear.
    root = tmp_path / "atomic"
    home, mnt = root / "home/user", root / "mnt"
    (root / "var/home/user").mkdir(parents=True)
    (root / "var/mnt/disk").mkdir(parents=True)
    (root / "home").symlink_to("var/home")
    mnt.symlink_to("var/mnt")
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(mnt),))
    games = tmp_path / "games"
    (games / "one").mkdir(parents=True)
    (games / "prefix").mkdir()
    (home / "Games").symlink_to(games)
    (mnt / "disk/link").symlink_to(games)
    argv, _ = gamesandbox.wrap(
        ["true"], {}, home=home, prefix=home / "Games/prefix",
        install_dir=mnt / "disk/link/one", host_tmp=True,
    )
    assert ("--bind", str(games / "prefix"), str(home.resolve() / "Games/prefix")) in _binds(argv)
    assert ("--bind", str(games / "one"), str(mnt.resolve() / "disk/link/one")) in _binds(argv)


def test_linked_cache_keeps_shader_and_locale_paths(tmp_path):
    home, prefix = _home_with_prefix(tmp_path)
    real = tmp_path / "cache"
    real.mkdir()
    (home / ".cache").symlink_to(real)
    cache = home / ".cache/nadare/sandbox-cache"
    env = {
        "XDG_CACHE_HOME": str(home / ".cache"),
        "MESA_SHADER_CACHE_DIR": str(cache / "shader-cache"),
        "LOCPATH": str(cache / "pv-locales"),
    }
    argv, _ = gamesandbox.wrap(["true"], env, prefix=prefix, home=home)
    assert ("--bind", str(cache.resolve()), str(cache)) in _binds(argv)
    files = tmp_path / "env"
    files.mkdir()
    gamesandbox.wrap_flatpak(["true"], env, prefix=prefix, home=home, env_dir=files)
    child = next(files.iterdir()).read_text().split("\0")
    assert f"XDG_CACHE_HOME={cache.resolve()}" in child
    assert f"MESA_SHADER_CACHE_DIR={cache.resolve()}/shader-cache" in child
    assert f"LOCPATH={cache.resolve()}/pv-locales" in child


def test_atomic_home_links_match_the_writable_mount_but_not_protected_paths(tmp_path, monkeypatch):
    from nadare.core import sandboxpaths

    root = tmp_path / "atomic"
    home = root / "home/user"
    (root / "var/home/user").mkdir(parents=True)
    (root / "home").symlink_to("var/home")
    monkeypatch.setenv("HOME", str(home))
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    refused = []
    argv, _ = gamesandbox.wrap(
        ["true"], {}, home=home, prefix=prefix, on_refused=refused.append,
        user_paths=[sandboxpaths.Entry("symlink", name, str(prefix))
                    for name in ("~/Mods", "~/.ssh/Mods")],
    )
    at = argv.index("--symlink")
    assert argv[at + 1 : at + 3] == [str(prefix), str(home.resolve() / "Mods")]
    assert len(refused) == 1 and ".ssh" in refused[0]
