# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace with the Sandbox ON: the paths Nadare writes must exist inside it (#1979).

Play, with the Sandbox turned on for Silver Palace, writes two files OUTSIDE the Sandbox that
name the game folder with Windows paths: the launcher's binding (``Z:\\\\...`` or ``C:\\\\...``)
and the game's ``SDKGamedata/Version/game.conf.dat``. The publisher's launcher then runs INSIDE
Nadare's bubblewrap Sandbox, where the home folder and the drives are replaced by per-run empty
folders and only some paths are bound back. If a path Nadare wrote resolves inside the Sandbox
to one of those empty folders (or to nothing), the launcher cannot see the game Nadare just
installed: it offers the 45 GB download again, or installs it somewhere that is thrown away.

These tests build the real bwrap command line with :func:`nadare.core.gamesandbox.wrap` (no
bwrap runs) and the real files with the real backend, then ask what each written path is inside
that command line: the same real folder, a private (empty, per-run) mount, or absent.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.core import backends, gamesandbox, sandboxpaths
from nadare.core import silverpalace_launcher as spl
from nadare.core.sandboxed import _broad_message
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"

#: What a path is inside the Sandbox.
SAME = "same"  # the same real folder on this computer, writable
PRIVATE = "private"  # an empty per-run folder: gone when the game stops
ABSENT = "absent"  # nothing answers there


def mount_ops(flags: list[str]) -> list[tuple[str, str | None, str]]:
    """``(kind, source, place)`` for every mount in a bwrap argument list, in order."""
    ops: list[tuple[str, str | None, str]] = []
    i = 0
    while i < len(flags):
        flag = flags[i]
        if flag in ("--bind", "--ro-bind", "--dev-bind") and i + 2 < len(flags):
            ops.append((flag[2:], flags[i + 1], flags[i + 2]))
            i += 3
        elif flag == "--tmpfs" and i + 1 < len(flags):
            ops.append(("tmpfs", None, flags[i + 1]))
            i += 2
        elif flag == "--symlink" and i + 2 < len(flags):
            ops.append(("symlink", flags[i + 1], flags[i + 2]))
            i += 3
        else:
            i += 1
    return ops


class Sandbox:
    """What a path is inside the mount namespace ``wrap`` built.

    Later mounts cover earlier ones at the same place (bwrap applies them in order); a folder
    under a mount that holds no such entry on the host does not exist inside. Symlinks are
    followed as the Sandbox would: the root is a bind of the host, so links outside a hidden
    folder still work, and an absolute link target is looked up inside the Sandbox again.
    """

    def __init__(self, flags: list[str]) -> None:
        # bwrap applies the mounts in order, and a later mount replaces the whole subtree it
        # lands on: a tmpfs over ~/Games hides a bind made earlier at ~/Games/G.
        self.mounts: dict[Path, tuple[str, str | None]] = {}
        for kind, source, place in mount_ops(flags):
            here = Path(place)
            for earlier in [p for p in self.mounts if p == here or here in p.parents]:
                del self.mounts[earlier]
            self.mounts[here] = (kind, source)

    def resolve(self, path: Path | str, _depth: int = 0) -> tuple[str, Path | None, bool]:
        """``(state, host path, read-only)`` for ``path`` as seen inside the Sandbox."""
        if _depth > 20:
            return ABSENT, None, False
        parts = Path(path).parts[1:]
        host: Path | None = Path("/")
        read_only = False
        for i in range(len(parts)):
            place = Path("/").joinpath(*parts[: i + 1])
            mount = self.mounts.get(place)
            if mount is not None:
                kind, source = mount
                if kind == "tmpfs":
                    host, read_only = None, False
                elif kind == "symlink":
                    target = Path(str(source))
                    if not target.is_absolute():
                        return ABSENT, None, False
                    return self.resolve(target.joinpath(*parts[i + 1 :]), _depth + 1)
                else:
                    host, read_only = Path(str(source)), kind == "ro-bind"
                continue
            if host is None:
                continue  # a private folder: nothing lives under it unless a mount says so
            host = host / parts[i]
            try:
                info = host.lstat()
            except OSError:
                host = None  # nothing there yet; a deeper mount may still answer
                continue
            if info.st_mode & 0o170000 == 0o120000:  # a link
                target = host.readlink()
                rest = parts[i + 1 :]
                if target.is_absolute():
                    return self.resolve(target.joinpath(*rest), _depth + 1)
                place = Path("/").joinpath(*parts[: i + 1]).parent / target
                return self.resolve(Path(place).joinpath(*rest), _depth + 1)
        if host is None:
            return PRIVATE, None, False
        if host.exists():
            return SAME, host, read_only
        return ABSENT, None, read_only


def flags_of(argv: list[str]) -> list[str]:
    return argv[1 : argv.index("--")]


def sandbox_of(argv: list[str]) -> Sandbox:
    return Sandbox(flags_of(argv))


def posix_of(windows: str, prefix: Path) -> Path:
    """The POSIX path a Windows path in the launcher's files stands for."""
    drive, _, rest = windows.replace("/", "\\").partition(":")
    parts = rest.lstrip("\\")
    if drive.lower() == "z":
        return Path("/") / parts.replace("\\", "/")
    assert drive.lower() == "c", windows
    return Path(prefix) / "drive_c" / parts.replace("\\", "/")


class Written:
    """The paths the launcher is told about, read back from the files Nadare wrote."""

    def __init__(self, prefix: Path, game: Path) -> None:
        self.folder = posix_of(self._binding(prefix), prefix)
        self.conf_folder = posix_of(self._conf(game)[0], prefix)
        self.conf_file = game.joinpath(*sp.GAME_CONF)

    @staticmethod
    def _binding(prefix: Path) -> str:
        text = spl.binding_path(prefix).read_text(encoding="utf-8")
        line = text.split("\n")[0]
        entries = json.loads(line)
        return entries[0]["SilverPalacerPath"]

    @staticmethod
    def _conf(game: Path) -> tuple[str, str]:
        line = game.joinpath(*sp.GAME_CONF).read_text(encoding="utf-8").split("\n")[0]
        fields: dict[str, str] = {}
        for item in json.loads(line):
            fields.update(item)
        return fields["SilverPalacerPath"], fields["gamePackageVersion"]


def write_like_play(prefix: Path, game: Path, tmp_path: Path, monkeypatch) -> Written:
    """Run the real Play step that writes both files (``_direct_argv``), then read them back."""
    backend = backends.get(KIND)(
        make_context(
            tmp_path, KIND, {"prefix": str(prefix), "install_dir": str(game), "secure_mode": True}
        )
    )
    monkeypatch.setattr(spl, "ensure_launcher", lambda pfx, **_kw: pfx)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._direct_argv(backend.direct_target())
    return Written(prefix, game)


def wrap_for(home: Path, prefix: Path, game: Path | None, **kw) -> list[str]:
    """The real bwrap command line Play builds for this game folder."""
    env = {
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "WINEPREFIX": str(prefix),
    }
    for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        (Path(env[key]) / "nadare").mkdir(parents=True, exist_ok=True)
    argv, _env = gamesandbox.wrap(
        ["/usr/bin/true"],
        env,
        prefix=prefix,
        install_dir=game,
        home=home,
        runner_dir=None,
        **kw,
    )
    return argv


# ---------------------------------------------------------------- the layouts
def _layout(root: Path) -> tuple[Path, Path]:
    home = root / "home" / "user"
    prefix = home / ".local/share/nadare/profiles/sp/prefix"
    (prefix / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    (home / ".local/share/umu").mkdir(parents=True)
    return home, prefix


def _plain(root: Path, monkeypatch) -> dict:
    home, prefix = _layout(root)
    game = home / "Games" / "Silver Palace"
    game.mkdir(parents=True)
    return {"home": home, "prefix": prefix, "game": game}


def _linked_disk(root: Path, monkeypatch) -> dict:
    home, prefix = _layout(root)
    disk = root / "disk" / "Silver Palace"
    disk.mkdir(parents=True)
    game = home / "Games" / "Silver Palace"
    game.parent.mkdir(parents=True)
    game.symlink_to(disk)
    return {"home": home, "prefix": prefix, "game": game}


def _hidden_drive(root: Path, monkeypatch) -> dict:
    """A second disk under /mnt: hidden whole inside the Sandbox, bound back per game."""
    drive = root / "mnt"
    (drive / "games" / "Silver Palace").mkdir(parents=True)
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(drive),))
    home, prefix = _layout(root)
    return {"home": home, "prefix": prefix, "game": drive / "games" / "Silver Palace"}


def _linked_home(root: Path, monkeypatch) -> dict:
    """Fedora Atomic: /home is a link to /var/home, so HOME is a link too."""
    real = root / "var-home" / "user"
    real.mkdir(parents=True)
    home = root / "home-link"
    home.symlink_to(real, target_is_directory=True)
    prefix = home / ".local/share/nadare/profiles/sp/prefix"
    (prefix / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    game = home / "Games" / "Silver Palace"
    game.mkdir(parents=True)
    return {"home": home, "prefix": prefix, "game": game}


def _linked_data_folder(root: Path, monkeypatch) -> dict:
    """Nadare's data folder on another disk behind a link: the prefix is reached through it."""
    home, prefix = _layout(root)
    target = root / "disk" / "nadare"
    target.parent.mkdir(parents=True)
    (home / ".local/share/nadare").rename(target)
    (home / ".local/share/nadare").symlink_to(target, target_is_directory=True)
    game = home / "Games" / "Silver Palace"
    game.mkdir(parents=True)
    return {"home": home, "prefix": prefix, "game": game}


def _link_into_a_hidden_drive(root: Path, monkeypatch) -> dict:
    """A link in the home that leads onto a hidden drive: shown only because the target is bound."""
    drive = root / "mnt"
    (drive / "games" / "Silver Palace").mkdir(parents=True)
    monkeypatch.setattr(gamesandbox, "_HIDDEN_MOUNTS", (str(drive),))
    home, prefix = _layout(root)
    game = home / "Games" / "Silver Palace"
    game.parent.mkdir(parents=True)
    game.symlink_to(drive / "games" / "Silver Palace")
    return {"home": home, "prefix": prefix, "game": game}


def _unicode(root: Path, monkeypatch) -> dict:
    home, prefix = _layout(root)
    game = home / "Games" / "Серебряный дворец — Silver Palace"
    game.mkdir(parents=True)
    return {"home": home, "prefix": prefix, "game": game}


def _inside_prefix(root: Path, monkeypatch) -> dict:
    """A game folder inside C: (the prefix), not on Z:."""
    home, prefix = _layout(root)
    game = prefix / "drive_c" / "Silver Palace"
    game.mkdir(parents=True)
    return {"home": home, "prefix": prefix, "game": game}


_LAYOUTS = [
    pytest.param(_plain, id="plain-home"),
    pytest.param(_linked_disk, id="link-to-another-disk"),
    pytest.param(_hidden_drive, id="second-disk-under-a-hidden-mount"),
    pytest.param(_linked_home, id="home-is-a-link"),
    pytest.param(_linked_data_folder, id="prefix-behind-a-link-to-another-disk"),
    pytest.param(_link_into_a_hidden_drive, id="link-that-leads-onto-a-hidden-drive"),
    pytest.param(_unicode, id="spaces-and-unicode"),
    pytest.param(_inside_prefix, id="inside-the-prefix-c-drive"),
]


@pytest.mark.parametrize("make", _LAYOUTS)
def test_the_folder_the_binding_names_is_the_same_real_folder_inside(make, tmp_path, monkeypatch):
    """The launcher opens the binding's folder first; inside it must be Nadare's real folder."""
    made = make(tmp_path, monkeypatch)
    written = write_like_play(made["prefix"], made["game"], tmp_path, monkeypatch)
    sandbox = sandbox_of(wrap_for(made["home"], made["prefix"], made["game"]))
    state, host, read_only = sandbox.resolve(written.folder)
    assert state == SAME, (written.folder, state)
    assert host == written.folder.resolve()
    assert read_only is False, "the launcher patches the game: its folder must be writable"
    assert written.conf_folder.resolve() == written.folder.resolve()  # held


@pytest.mark.parametrize("make", _LAYOUTS)
def test_the_version_file_the_launcher_patches_is_writable_inside(make, tmp_path, monkeypatch):
    """``game.conf.dat`` sits in the game folder and the launcher rewrites it after a patch."""
    made = make(tmp_path, monkeypatch)
    written = write_like_play(made["prefix"], made["game"], tmp_path, monkeypatch)
    sandbox = sandbox_of(wrap_for(made["home"], made["prefix"], made["game"]))
    state, host, read_only = sandbox.resolve(written.conf_file)
    assert state == SAME, (written.conf_file, state)
    assert host == written.conf_file.resolve()
    assert read_only is False


@pytest.mark.parametrize("make", _LAYOUTS)
def test_the_binding_file_is_inside_the_bound_prefix_and_writable(make, tmp_path, monkeypatch):
    """The launcher writes its own binding when the user picks a folder: the prefix holds it."""
    made = make(tmp_path, monkeypatch)
    write_like_play(made["prefix"], made["game"], tmp_path, monkeypatch)
    binding = spl.binding_path(made["prefix"])
    assert binding.is_file()
    sandbox = sandbox_of(wrap_for(made["home"], made["prefix"], made["game"]))
    state, host, read_only = sandbox.resolve(binding)
    assert state == SAME and host == binding.resolve() and read_only is False


def test_the_disk_backed_scratch_of_2045_keeps_the_game_folder_the_same(tmp_path, monkeypatch):
    """With a per-run scratch home and drive (#2045) the game folder is still the real one."""
    made = _hidden_drive(tmp_path, monkeypatch)
    scratch = gamesandbox.SandboxScratch.create(
        home=made["home"], prefix=made["prefix"], install_dir=made["game"]
    )
    try:
        written = write_like_play(made["prefix"], made["game"], tmp_path, monkeypatch)
        argv = wrap_for(
            made["home"],
            made["prefix"],
            made["game"],
            scratch_home=scratch.home_dir,
            scratch_mounts=scratch.mount_dirs,
        )
        sandbox = sandbox_of(argv)
        state, host, _ro = sandbox.resolve(written.folder)
        assert state == SAME and host == written.folder.resolve()
        # The hidden drive is this run's own empty folder, not the disk it hides (the tree of
        # this test lives under the machine's /tmp, which the Sandbox also makes private, so
        # the home's scratch mount is covered here; #2045's home scratch is tested on its own).
        drive = Path(str(made["game"].parent.parent))
        assert sandbox.resolve(drive)[:2] == (SAME, scratch.mount_dirs[str(drive.resolve())])
    finally:
        scratch.cleanup()


def test_a_game_folder_that_is_a_link_to_the_home_is_refused_with_a_plain_reason(
    tmp_path, monkeypatch
):
    """The one symlink the Sandbox cannot show: Play must stop with a reason, not a log line."""
    made = _plain(tmp_path, monkeypatch)
    link = made["home"] / "Games" / "Linked Palace"
    link.symlink_to(made["home"])
    with pytest.raises(gamesandbox.BroadBindError) as err:
        wrap_for(made["home"], made["prefix"], link)
    text = _broad_message(err.value, subject="game")
    assert "Move the game into a library" in text and "turn Sandbox off" in text  # held


def test_a_game_folder_that_is_the_home_itself_is_refused(tmp_path, monkeypatch):
    made = _plain(tmp_path, monkeypatch)
    with pytest.raises(gamesandbox.BroadBindError):
        wrap_for(made["home"], made["prefix"], made["home"])  # held


@pytest.mark.xfail(
    strict=True,
    reason="known: Sandbox design limit (user path table order), not Silver Palace",
)
def test_a_private_folder_over_the_game_folder_does_not_hide_it(tmp_path, monkeypatch):
    """A player's own private folder (``sandbox_tmpfs``) must not cover the game folder.

    The game's own path tables go on the command line last, so a private folder listed over
    ``~/Games`` replaces the bound game folder with an empty one: the launcher then sees an
    empty folder where Nadare's binding points, and a download made there goes to memory.
    """
    made = _plain(tmp_path, monkeypatch)
    written = write_like_play(made["prefix"], made["game"], tmp_path, monkeypatch)
    entry = sandboxpaths.Entry("tmpfs", str(made["home"] / "Games"))
    argv = wrap_for(made["home"], made["prefix"], made["game"], user_paths=[entry])
    state, _host, _ro = sandbox_of(argv).resolve(written.folder)
    assert state == SAME, (
        "the player's private folder hides the game folder the launcher is told about"
    )


# ---------------------------------------------------------------- the Flatpak Sandbox
def _flatpak(home: Path, prefix: Path, game: Path | None, tmp_path: Path) -> list[str]:
    (tmp_path / "run").mkdir(exist_ok=True)
    launcher = prefix / "drive_c" / "Program Files" / "SilverPalaceLauncherGlobal" / "Launcher.exe"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_bytes(b"MZ")
    env = {
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
    }
    cmd, _env = gamesandbox.wrap_flatpak(
        [str(launcher), spl.SHORTCUT_ARG],
        env,
        prefix=prefix,
        install_dir=game,
        home=home,
        env_dir=tmp_path / "run",
    )
    return cmd


def _exposed(cmd: list[str]) -> list[Path]:
    return [
        Path(arg.split("=", 1)[1])
        for arg in cmd
        if arg.startswith("--sandbox-expose-path=") or arg.startswith("--sandbox-expose-path-ro=")
    ]


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(_plain, id="plain-home"),
        pytest.param(_linked_disk, id="link-to-another-disk"),
        pytest.param(_hidden_drive, id="second-disk-under-a-hidden-mount"),
    ],
)
def test_the_flatpak_sandbox_shows_the_folder_the_binding_names(make, tmp_path, monkeypatch):
    """Flatpak shows only what it is asked to show: the launcher's folder must be in there."""
    made = make(tmp_path, monkeypatch)
    written = write_like_play(made["prefix"], made["game"], tmp_path, monkeypatch)
    exposed = _exposed(_flatpak(made["home"], made["prefix"], made["game"], tmp_path))
    # Lexically: the launcher inside the Flatpak has no symlinks of the host to follow.
    shown = written.folder
    assert any(shown == path or shown.is_relative_to(path) for path in exposed), (
        f"the binding names {written.folder}, which the Flatpak Sandbox does not show "
        f"(it shows {[str(p) for p in exposed]})"
    )
