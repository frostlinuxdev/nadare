# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-game Sandbox path tables (#1955).

A game's profile can list extra paths for its Sandbox: read-only paths, writable binds, links
made inside the Sandbox, and extra private folders (tmpfs). Each entry is checked; one that is
relative, holds ``..``, is missing (binds), or would give back what the Sandbox hides is left out
with one log line, and the game still starts. No entry means the command line of before.
"""

from __future__ import annotations

import logging

import pytest
from _backend_helpers import make_context

from nadare.backends import launcher
from nadare.core import gamesandbox, sandbox, sandboxpaths, sandboxreport


@pytest.fixture
def layout(tmp_path, monkeypatch):
    home = tmp_path / "home" / "user"
    prefix = tmp_path / "games" / "g" / "prefix"
    runtime = tmp_path / "run" / "user" / "1000"
    mods = tmp_path / "disk" / "games" / "mods"
    for d in (home, prefix, runtime, mods, home / ".config" / "nadare"):
        d.mkdir(parents=True)
    (runtime / "bus").touch()
    env = {
        "HOME": str(home),
        "XDG_RUNTIME_DIR": str(runtime),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
    }
    monkeypatch.setattr(gamesandbox, "runtime_copies", lambda: [])
    return {"home": home, "prefix": prefix, "runtime": runtime, "mods": mods, "env": env,
            "tmp": tmp_path}  # fmt: skip


def _wrap(layout, profile=None, **kw):
    return gamesandbox.wrap(
        ["game.exe"],
        layout["env"],
        prefix=layout["prefix"],
        home=layout["home"],
        user_paths=sandboxpaths.read(profile or {}),
        **kw,
    )


def _check(layout, entry):
    return sandboxpaths.check(entry, home=layout["home"], env=layout["env"])


# --- nothing set: the command line of before ------------------------------------------------


def test_no_entries_is_exactly_the_command_line_of_before(layout):
    before = gamesandbox.wrap(
        ["game.exe"], layout["env"], prefix=layout["prefix"], home=layout["home"]
    )
    for profile in ({}, {"sandbox_bind": []}, {"extra": {"sandbox_tmpfs": []}}):
        assert _wrap(layout, profile) == before


def test_entries_only_add_their_own_flags(layout):
    """With entries, taking their flags out leaves the old command line, byte for byte."""
    before, _ = gamesandbox.wrap(
        ["game.exe"], layout["env"], prefix=layout["prefix"], home=layout["home"]
    )
    mods = str(layout["mods"])
    after, _ = _wrap(layout, {"sandbox_bind": [mods]})
    added = ["--bind", mods, mods]
    start = next(i for i in range(len(after)) if after[i : i + 3] == added)
    assert after[:start] + after[start + 3 :] == before


# --- each kind -------------------------------------------------------------------------------


def test_each_kind_gives_its_bwrap_flag(layout):
    mods = layout["mods"]
    saves = layout["tmp"] / "disk" / "saves"
    saves.mkdir()
    argv, _ = _wrap(
        layout,
        {
            "sandbox_read_only": [str(mods)],
            "sandbox_bind": [str(saves)],
            "sandbox_symlinks": [{"link": str(layout["home"] / "Mods"), "target": str(mods)}],
            "sandbox_tmpfs": [str(layout["tmp"] / "disk" / "scratch")],
        },
    )
    flags = argv[1 : argv.index("--")]
    tail = flags[-11:]
    assert tail == [
        "--tmpfs", str(layout["tmp"] / "disk" / "scratch"),
        "--bind", str(saves), str(saves),
        "--ro-bind", str(mods), str(mods),
        "--symlink", str(mods), str(layout["home"] / "Mods"),
    ]  # fmt: skip


def test_entries_in_extra_are_read_too(layout):
    argv, _ = _wrap(layout, {"extra": {"sandbox_read_only": [str(layout["mods"])]}})
    assert argv[argv.index("--") - 3 : argv.index("--")] == [
        "--ro-bind", str(layout["mods"]), str(layout["mods"]),
    ]  # fmt: skip


def test_a_tilde_path_is_expanded(layout, monkeypatch):
    monkeypatch.setenv("HOME", str(layout["home"]))
    (layout["home"] / "Mods").mkdir()
    checked = _check(layout, sandboxpaths.Entry("bind", "~/Mods"))
    assert checked.reason == ""
    assert checked.source == (layout["home"] / "Mods").resolve()


# --- rejected entries: one log line, the game still starts -----------------------------------


@pytest.mark.parametrize(
    ("raw", "words"),
    [
        ("games/mods", "absolute"),
        ("/mnt/games/../../etc", ".."),
        ("/nowhere/at/all/1955", "does not exist"),
    ],
)
def test_bad_paths_are_left_out_with_one_line(layout, caplog, raw, words):
    caplog.set_level(logging.WARNING, logger="nadare.core.gamesandbox")
    argv, _ = _wrap(layout, {"sandbox_bind": [raw]})
    assert raw not in argv
    assert argv[-1] == "game.exe"
    lines = [r.getMessage() for r in caplog.records if raw in r.getMessage()]
    assert len(lines) == 1, lines
    assert words in lines[0]


@pytest.mark.parametrize(
    "where",
    [
        lambda L: "/",
        lambda L: str(L["home"]),
        lambda L: str(L["home"].parent),
        lambda L: "/mnt",
        lambda L: "/media",
        lambda L: "/run/media",
        lambda L: str(L["runtime"]),
        lambda L: str(L["runtime"] / "bus"),
        lambda L: str(L["runtime"].parent),
        lambda L: "/proc",
        lambda L: "/proc/self",
        lambda L: "/sys",
        lambda L: "/sys/class",
        lambda L: "/dev",
        lambda L: str(L["home"] / ".config" / "nadare"),
        lambda L: str(L["home"] / ".config"),
        lambda L: str(L["home"] / ".local" / "share" / "nadare" / "x"),
        lambda L: str(L["home"] / ".ssh"),
    ],
)
@pytest.mark.parametrize("kind", ["bind", "read_only", "tmpfs"])
def test_what_the_sandbox_hides_cannot_be_given_back(layout, where, kind):
    path = where(layout)
    checked = _check(layout, sandboxpaths.Entry(kind, path))
    assert checked.reason, f"{kind} {path} should be refused"
    assert "does not exist" not in checked.reason


def test_a_folder_inside_a_drive_folder_is_allowed(layout):
    checked = _check(layout, sandboxpaths.Entry("tmpfs", "/mnt/games/mods"))
    assert checked.reason == ""
    checked = _check(layout, sandboxpaths.Entry("bind", str(layout["mods"])))
    assert checked.reason == ""


def test_a_host_link_is_resolved_and_checked_again(layout):
    sneaky = layout["tmp"] / "disk" / "to-home"
    sneaky.symlink_to(layout["home"])
    checked = _check(layout, sandboxpaths.Entry("read_only", str(sneaky)))
    assert "home" in checked.reason
    good = layout["tmp"] / "disk" / "to-mods"
    good.symlink_to(layout["mods"])
    checked = _check(layout, sandboxpaths.Entry("bind", str(good)))
    assert checked.reason == ""
    assert checked.source == layout["mods"].resolve()


def test_a_bound_link_is_bound_at_its_real_place(layout):
    # In the hidden home, so the result does not depend on where pytest keeps tmp_path.
    good = layout["home"] / "to-mods"
    good.symlink_to(layout["mods"])
    argv, _ = _wrap(layout, {"sandbox_bind": [str(good)]})
    real = str(layout["mods"].resolve())
    flags = argv[: argv.index("--")]
    assert any(flags[i : i + 3] == ["--bind", real, real] for i in range(len(flags)))
    # The link itself sits in the hidden home, so it is bound at its own path too.
    assert ["--bind", real, str(good)] == flags[-3:]


def test_a_link_where_something_already_is_is_refused(layout):
    taken = layout["tmp"] / "disk" / "games"
    checked = _check(layout, sandboxpaths.Entry("symlink", str(taken), str(layout["mods"])))
    assert "already" in checked.reason


def test_a_link_needs_absolute_paths_on_both_ends(layout):
    link = str(layout["home"] / "Mods")
    assert _check(layout, sandboxpaths.Entry("symlink", link, "mods")).reason
    assert _check(layout, sandboxpaths.Entry("symlink", "Mods", str(layout["mods"]))).reason
    assert _check(layout, sandboxpaths.Entry("symlink", link, "/a/../b")).reason
    assert _check(layout, sandboxpaths.Entry("symlink", "/proc/x", "/a")).reason


def test_malformed_tables_are_refused_entry_by_entry(layout, caplog):
    caplog.set_level(logging.WARNING, logger="nadare.core.gamesandbox")
    entries = sandboxpaths.read(
        {
            "sandbox_bind": str(layout["mods"]),  # a string, not a list
            "sandbox_symlinks": ["/a -> /b", {"link": "/x"}],
            "sandbox_tmpfs": [3, str(layout["tmp"] / "scratch")],
        }
    )
    reasons = [bool(_check(layout, e).reason) for e in entries]
    assert reasons.count(False) == 1
    argv, _ = _wrap(
        layout,
        {
            "sandbox_bind": str(layout["mods"]),
            "sandbox_tmpfs": [3, str(layout["tmp"] / "scratch")],
        },
    )
    assert argv[argv.index("--") - 2 : argv.index("--")] == [
        "--tmpfs", str(layout["tmp"] / "scratch"),
    ]  # fmt: skip
    assert len([r for r in caplog.records if "Sandbox" in r.getMessage()]) >= 2


# --- the launch and the Flatpak ---------------------------------------------------------------


def test_the_profile_tables_reach_the_wrapper(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    backend = launcher.NikkeBackend(
        make_context(
            tmp_path,
            launcher.NikkeBackend.kind,
            {"secure_mode": True, "extra": {"sandbox_read_only": [str(mods)]}},
        )
    )
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(backend, "_sandbox_check", lambda _: gamesandbox.Located(binary="bwrap"))
    monkeypatch.setattr(backend, "_sandbox_prefix", lambda: tmp_path / "prefix")
    monkeypatch.setattr(backend, "_sandbox_game_dir", lambda: None)
    (tmp_path / "prefix").mkdir(exist_ok=True)
    argv, _ = backend._secure_wrap(["true"], {}, links=False)
    assert argv[argv.index("--") - 3 : argv.index("--")] == ["--ro-bind", str(mods), str(mods)]


def test_the_flatpak_exposes_binds_and_leaves_out_the_rest(layout, caplog):
    caplog.set_level(logging.WARNING, logger="nadare.core.gamesandbox")
    envdir = layout["tmp"] / "envdir"
    envdir.mkdir()
    saves = layout["tmp"] / "disk" / "saves"
    saves.mkdir()
    argv, _ = gamesandbox.wrap_flatpak(
        ["/bin/true"],
        layout["env"],
        prefix=layout["prefix"],
        home=layout["home"],
        env_dir=envdir,
        user_paths=sandboxpaths.read(
            {
                "sandbox_read_only": [str(layout["mods"])],
                "sandbox_bind": [str(saves), str(layout["home"])],
                "sandbox_tmpfs": ["/mnt/games/x"],
                "sandbox_symlinks": [{"link": "/opt/x1955", "target": "/b"}],
            }
        ),
    )
    assert f"--sandbox-expose-path-ro={layout['mods']}" in argv
    assert f"--sandbox-expose-path={saves}" in argv
    assert f"--sandbox-expose-path={layout['home']}" not in argv
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "/mnt/games/x" in messages and "/opt/x1955" in messages


# --- the report -------------------------------------------------------------------------------


def test_the_report_lists_each_games_extra_paths(layout):
    profiles = {
        "on": {
            "backend": "launcher-nikke",
            "title": "Game On",
            "secure_mode": True,
            "sandbox_read_only": [str(layout["mods"])],
            "sandbox_bind": [str(layout["home"])],
        },
        "off": {
            "backend": "launcher-nikke",
            "secure_mode": False,
            "sandbox_bind": [str(layout["mods"])],
        },
        "none": {"backend": "launcher-nikke", "secure_mode": True},
    }
    found = sandboxreport.extra_paths(profiles, home=layout["home"], env=layout["env"])
    assert [(f.profile, f.kind, f.path, bool(f.reason)) for f in found] == [
        ("on", "bind", str(layout["home"]), True),
        ("on", "read_only", str(layout["mods"]), False),
    ]
    text = "\n".join(sandboxreport.extra_lines(found))
    assert "Game On" in text and str(layout["mods"]) in text and "left out" in text


def test_the_drive_folders_match_what_the_sandbox_hides():
    assert set(sandboxpaths.DRIVE_FOLDERS) == set(gamesandbox._HIDDEN_MOUNTS)


def test_doctor_prints_the_extra_paths(layout, monkeypatch, capsys):
    from types import SimpleNamespace

    from nadare import doctor

    monkeypatch.setattr(sandboxreport.Path, "home", lambda: layout["home"])
    monkeypatch.setattr(sandboxreport.os, "environ", dict(layout["env"]))
    profiles = {
        "g": {
            "backend": "launcher-nikke",
            "secure_mode": True,
            "sandbox_tmpfs": ["relative"],
        }
    }
    doctor._print_sandbox_paths(SimpleNamespace(profiles=profiles))
    out = capsys.readouterr().out
    assert "Sandbox: extra paths for g:" in out
    assert "private folder relative (left out: is not an absolute path)" in out


# --- links: only where bubblewrap can make them ----------------------------------------------


def test_a_link_in_a_folder_the_sandbox_cannot_write_is_left_out(layout, caplog):
    """bubblewrap fails the whole launch on a link it cannot make (``/opt``): refuse it first."""
    caplog.set_level(logging.WARNING, logger="nadare.core.gamesandbox")
    told: list[str] = []
    scratch = layout["tmp"] / "disk" / "scratch"
    argv, _ = _wrap(
        layout,
        {
            "sandbox_tmpfs": [str(scratch)],
            "sandbox_symlinks": [
                {"link": "/opt/modlink1955", "target": str(layout["mods"])},
                {"link": str(layout["home"] / "Mods"), "target": str(layout["mods"])},
                {"link": str(layout["prefix"] / "mods"), "target": str(layout["mods"])},
                {"link": str(scratch / "mods"), "target": str(layout["mods"])},
                {"link": "/tmp/modlink1955", "target": str(layout["mods"])},
            ],
        },
        on_refused=told.append,
    )
    links = [argv[i + 2] for i, f in enumerate(argv) if f == "--symlink"]
    assert links == [str(layout["home"] / "Mods"), str(layout["prefix"] / "mods"),
                     str(scratch / "mods")]  # fmt: skip
    assert argv[-1] == "game.exe"
    assert len(told) == 2
    assert "/opt" in told[0] and "cannot be written" in told[0] and "sandbox_bind" in told[0]
    assert "/tmp" in told[1]
    logged = [r.getMessage() for r in caplog.records if "modlink1955" in r.getMessage()]
    assert len(logged) == 2 and "/opt/modlink1955" in logged[0]


def test_a_link_under_a_read_only_path_is_left_out(layout):
    told: list[str] = []
    _wrap(
        layout,
        {
            "sandbox_read_only": [str(layout["mods"])],
            "sandbox_symlinks": [{"link": str(layout["mods"] / "x"), "target": "/a"}],
        },
        on_refused=told.append,
    )
    assert len(told) == 1 and "cannot be written" in told[0]


def test_a_refused_entry_reaches_the_games_log_panel(tmp_path, monkeypatch):
    backend = launcher.NikkeBackend(
        make_context(
            tmp_path,
            launcher.NikkeBackend.kind,
            {"secure_mode": True, "sandbox_symlinks": [{"link": "/opt/m1955", "target": "/a"}]},
        )
    )
    shown: list[str] = []
    monkeypatch.setattr(backend, "info", lambda message, **_k: shown.append(message))
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(backend, "_sandbox_check", lambda _: gamesandbox.Located(binary="bwrap"))
    monkeypatch.setattr(backend, "_sandbox_prefix", lambda: tmp_path / "prefix")
    monkeypatch.setattr(backend, "_sandbox_game_dir", lambda: None)
    (tmp_path / "prefix").mkdir(exist_ok=True)
    backend._secure_wrap(["true"], {}, links=False)
    assert any("/opt/m1955" in line and "leaving out" in line for line in shown)


# --- real bubblewrap -----------------------------------------------------------------------------


@pytest.fixture
def bwrap_here():
    import shutil
    import subprocess

    binary = shutil.which("bwrap")
    if binary is None:
        pytest.skip("bubblewrap is absent")
    probe = subprocess.run(
        [binary, "--dev-bind", "/", "/", "--tmpfs", "/tmp", "/bin/true"],
        capture_output=True,
        timeout=20,
    )
    if probe.returncode != 0:
        pytest.skip(f"bubblewrap cannot run here: {probe.stderr.decode(errors='replace')}")
    return binary


def test_real_bwrap_runs_the_tables_and_skips_a_bad_link(layout, bwrap_here):
    import subprocess

    saves = layout["tmp"] / "disk" / "saves"
    saves.mkdir()
    (layout["mods"] / "mod.txt").write_text("mod\n")
    home_link = layout["home"] / "Mods"
    script = (
        f'echo saved > "{saves}/out.txt" || exit 11; '
        f'if echo x > "{layout["mods"]}/new.txt" 2>/dev/null; then exit 12; fi; '
        f'cat "{layout["mods"]}/mod.txt" >/dev/null || exit 13; '
        f'[ "$(cat "{home_link}/mod.txt")" = mod ] || exit 14; '
        "[ -e /opt/modlink1955 ] && exit 15; "
        "echo ran"
    )
    argv, env = gamesandbox.wrap(
        ["/bin/sh", "-c", script],
        {**layout["env"], "PATH": "/usr/bin:/bin"},
        prefix=layout["prefix"],
        home=layout["home"],
        bwrap=bwrap_here,
        user_paths=sandboxpaths.read(
            {
                "sandbox_bind": [str(saves)],
                "sandbox_read_only": [str(layout["mods"])],
                "sandbox_symlinks": [
                    {"link": str(home_link), "target": str(layout["mods"])},
                    {"link": "/opt/modlink1955", "target": str(layout["mods"])},
                ],
            }
        ),
    )
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, (done.returncode, done.stderr)
    assert done.stdout.strip() == "ran"
    assert (saves / "out.txt").read_text() == "saved\n"
    assert not (layout["mods"] / "new.txt").exists()


def test_nadares_own_folders_are_protected_when_the_game_env_differs(tmp_path, monkeypatch):
    """paths.*_dir() already end in the app's name; it was appended twice (#2260)."""
    from nadare.core import paths, sandboxpaths

    mine = tmp_path / "elsewhere"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(mine / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(mine / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(mine / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(mine / "cache"))
    found = {folder for folder, _what in sandboxpaths.protected_folders(tmp_path / "home", {})}
    for own in (paths.config_dir(), paths.data_dir(), paths.state_dir(), paths.cache_dir()):
        assert own.resolve() in found


def test_a_link_made_by_the_last_launch_is_accepted(tmp_path):
    """A link made in a bound folder (the prefix, the game folder) stays on the host; the
    second launch must not refuse its own link (#2260)."""
    from nadare.core import sandboxpaths

    target = tmp_path / "mods"
    target.mkdir()
    link = tmp_path / "game" / "Mods"
    link.parent.mkdir()
    link.symlink_to(target)
    entry = sandboxpaths.Entry("symlink", str(link), str(target))
    checked = sandboxpaths.check(entry, home=tmp_path / "home", env={})
    assert checked.ok and checked.place == link


def test_a_link_over_another_link_is_still_refused(tmp_path):
    from nadare.core import sandboxpaths

    link = tmp_path / "game" / "Mods"
    link.parent.mkdir()
    link.symlink_to(tmp_path / "other")
    entry = sandboxpaths.Entry("symlink", str(link), str(tmp_path / "mods"))
    checked = sandboxpaths.check(entry, home=tmp_path / "home", env={})
    assert checked.reason == "already exists on this computer"


def test_retargeting_a_nadare_made_symlink_replaces_it_on_next_launch(layout):
    """Changing a sandbox_symlinks target after Launch 1 replaces the old Nadare link (#2269)."""
    mods_v1 = layout["mods"]
    mods_v2 = layout["tmp"] / "disk" / "games" / "mods_v2"
    mods_v2.mkdir(parents=True)
    link = layout["prefix"] / "Mods"

    # Launch 1 creates the link in the bound prefix folder.
    refused: list[str] = []
    argv1, _ = _wrap(
        layout,
        {"sandbox_symlinks": [{"link": str(link), "target": str(mods_v1)}]},
        on_refused=refused.append,
    )
    assert refused == []
    assert ["--symlink", str(mods_v1), str(link)] == argv1[
        argv1.index("--symlink") : argv1.index("--symlink") + 3
    ]
    link.symlink_to(mods_v1)  # what bwrap leaves in the bound folder

    # Launch 2 retargets the same link to mods_v2.
    argv2, _ = _wrap(
        layout,
        {"sandbox_symlinks": [{"link": str(link), "target": str(mods_v2)}]},
        on_refused=refused.append,
    )
    assert refused == []
    assert "--symlink" in argv2
    idx = argv2.index("--symlink")
    assert argv2[idx : idx + 3] == ["--symlink", str(mods_v2), str(link)]
    assert not link.exists() and not link.is_symlink()


def test_retargeting_does_not_replace_a_link_or_file_the_user_changed(layout):
    """If the user changed the link after Launch 1, Launch 2 refuses and keeps it (#2269)."""
    mods_v1 = layout["mods"]
    mods_v2 = layout["tmp"] / "disk" / "games" / "mods_v2"
    user_other = layout["tmp"] / "disk" / "games" / "user_other"
    mods_v2.mkdir(parents=True)
    user_other.mkdir(parents=True)
    link = layout["prefix"] / "Mods"

    _wrap(layout, {"sandbox_symlinks": [{"link": str(link), "target": str(mods_v1)}]})
    # User creates their own link to a different target instead of Nadare's mods_v1.
    link.symlink_to(user_other)

    refused: list[str] = []
    argv2, _ = _wrap(
        layout,
        {"sandbox_symlinks": [{"link": str(link), "target": str(mods_v2)}]},
        on_refused=refused.append,
    )
    assert any("already exists on this computer" in line for line in refused)
    assert "--symlink" not in argv2
    assert link.is_symlink() and link.readlink() == user_other
