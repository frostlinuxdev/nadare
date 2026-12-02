# SPDX-License-Identifier: GPL-3.0-or-later
"""Sandbox umu runtime binds (Layout E) and variant-aware setup (#2012).

Why #2012 stays closed under Layout E:
- The AppArmor glob ``<umu>/*/pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap`` needs a
  folder directly in the umu root, which is bound read-only so no new folder can be created.
- Each existing runtime's ``pressure-vessel`` (and every other top-level entry except ``var`` and
  ``*_platform_*``) is overlaid with ``--ro-bind`` after the runtime's writable ``--bind``, so
  ``<rt>/pressure-vessel`` is a read-only mount point and cannot be written, renamed or replaced
  (EBUSY).
- Anything created deeper inside the writable runtime dir (``<rt>/x/pressure-vessel/...``,
  ``<rt>/var/...``, ``<rt>/<platform>/...``) has an extra path segment that ``*`` does not match.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import wine as generic_wine
from nadare.core import gamesandbox, umu, userns


def _binds(argv: list[str]) -> list[tuple[str, str, str]]:
    flags = argv[1 : argv.index("--")]
    return [
        (flags[i], flags[i + 1], flags[i + 2])
        for i in range(len(flags))
        if flags[i] in ("--bind", "--ro-bind")
    ]


def _setup_home(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    home = tmp_path / "home" / "user"
    prefix = home / ".local/share/nadare/profiles/g/prefix"
    umu_dir = home / ".local/share/umu"
    for d in (prefix, umu_dir):
        d.mkdir(parents=True)
    env = {
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
    }
    return home, prefix, env


def _make_runtime(root: Path, name: str = "steamrt4", *, with_var: bool = False) -> Path:
    rt = root / name
    rt.mkdir(parents=True, exist_ok=True)
    entry = rt / "_v2-entry-point"
    entry.write_text("#!/bin/sh\n")
    entry.chmod(0o755)
    srt = rt / "pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap"
    srt.parent.mkdir(parents=True, exist_ok=True)
    srt.write_text("#!/bin/sh\n")
    srt.chmod(0o755)
    (rt / "run").write_text("#!/bin/sh\n")
    (rt / "VERSIONS.txt").write_text("4.0\n")
    ref = rt / f"{name}_platform_4.0.20261110" / "files" / ".ref"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text("")
    if with_var:
        (rt / "var").mkdir(exist_ok=True)
    return rt


def _effective_bind_flag(binds: list[tuple[str, str, str]], path: Path) -> str | None:
    """Return the last bind flag (``--bind`` or ``--ro-bind``) covering ``path``."""
    last: str | None = None
    for flag, _src, dst in binds:
        if path.is_relative_to(Path(dst)):
            last = flag
    return last


def _apparmor_attachments(profile: str, home: Path) -> list[str]:
    """Extract the path glob patterns from ``userns.profile_text()``."""
    patterns: list[str] = []
    for match in re.finditer(r"^\s*profile\s+\S+\s+(.+?)\s+flags=", profile, re.MULTILINE):
        raw = match.group(1).strip()
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1]
        raw = re.sub(r"\\(.)", r"\1", raw)
        patterns.append(raw.replace("@{HOME}", str(home)))
    return patterns


def _matches_one_segment_glob(path: Path, pattern: str) -> bool:
    """Match ``path`` against an AppArmor glob where ``*`` matches a single path segment."""
    path_parts = path.as_posix().split("/")
    pat_parts = pattern.split("/")
    if len(path_parts) != len(pat_parts):
        return False
    return all(
        fnmatch.fnmatchcase(seg, pat) for seg, pat in zip(path_parts, pat_parts, strict=True)
    )


def test_shared_umu_runtime_is_bound_read_only_with_only_lock_writable(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    umu_dir = home / ".local/share/umu"
    lock = umu_dir / "umu.lock"

    argv, wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    assert ("--ro-bind", str(umu_dir), str(umu_dir)) in binds
    assert ("--bind", str(umu_dir), str(umu_dir)) not in binds
    assert lock.is_file()
    assert ("--bind", str(lock), str(lock)) in binds
    assert binds.index(("--bind", str(lock), str(lock))) > binds.index(
        ("--ro-bind", str(umu_dir), str(umu_dir))
    )
    assert wrapped_env["UMU_RUNTIME_UPDATE"] == "0"
    assert "UMU_RUNTIME_UPDATE" not in env


def test_owned_umu_runtime_is_bound_read_only_with_only_lock_writable(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    owned_base = home / ".local/share/nadare/umu-runtime"
    (owned_base / "umu").mkdir(parents=True)
    env["UMU_FOLDERS_PATH"] = str(owned_base)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)
    lock = owned_base / "umu" / "umu.lock"

    assert ("--ro-bind", str(owned_base), str(owned_base)) in binds
    assert ("--bind", str(owned_base), str(owned_base)) not in binds
    assert lock.is_file()
    assert ("--bind", str(lock), str(lock)) in binds
    assert binds.index(("--bind", str(lock), str(lock))) > binds.index(
        ("--ro-bind", str(owned_base), str(owned_base))
    )


def test_owned_umu_runtime_without_umu_subdir_does_not_create_lock(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    owned_base = home / ".local/share/nadare/umu-runtime"
    owned_base.mkdir(parents=True)
    env["UMU_FOLDERS_PATH"] = str(owned_base)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    assert ("--ro-bind", str(owned_base), str(owned_base)) in binds
    assert ("--bind", str(owned_base), str(owned_base)) not in binds
    assert not (owned_base / "umu").exists()


def test_symlinked_umu_lock_is_not_bound_writable(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    secret = home / "secret.txt"
    secret.write_text("keep out")
    lock = home / ".local/share/umu/umu.lock"
    lock.symlink_to(secret)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    assert ("--ro-bind", str(home / ".local/share/umu"), str(home / ".local/share/umu")) in binds
    assert ("--bind", str(lock), str(lock)) not in binds
    assert ("--bind", str(secret), str(secret)) not in binds
    assert ("--bind", str(secret), str(lock)) not in binds


def test_symlinked_umu_folder_aliases_read_only_and_lock_writable(tmp_path: Path) -> None:
    home = tmp_path / "home" / "user"
    prefix = home / ".local/share/nadare/profiles/g/prefix"
    prefix.mkdir(parents=True)
    disk_umu = tmp_path / "disk" / "umu"
    disk_umu.mkdir(parents=True)
    written_umu = home / ".local/share/umu"
    written_umu.parent.mkdir(parents=True, exist_ok=True)
    written_umu.symlink_to(disk_umu)
    env = {"HOME": str(home), "XDG_DATA_HOME": str(home / ".local/share")}

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    assert ("--ro-bind", str(disk_umu), str(disk_umu)) in binds
    assert ("--ro-bind", str(disk_umu), str(written_umu)) in binds
    assert ("--bind", str(disk_umu), str(disk_umu)) not in binds
    assert ("--bind", str(disk_umu), str(written_umu)) not in binds
    assert ("--bind", str(disk_umu / "umu.lock"), str(disk_umu / "umu.lock")) in binds
    assert ("--bind", str(disk_umu / "umu.lock"), str(written_umu / "umu.lock")) in binds


def test_runtime_dir_is_bound_writable_with_tool_entries_read_only_after_it(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    umu_dir = home / ".local/share/umu"
    rt = _make_runtime(umu_dir, "steamrt4", with_var=False)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    # var is not pre-created on the host: pressure-vessel creates it inside the writable runtime.
    assert not (rt / "var").exists()
    assert ("--bind", str(rt), str(rt)) in binds
    rt_idx = binds.index(("--bind", str(rt), str(rt)))
    assert rt_idx > binds.index(("--ro-bind", str(umu_dir), str(umu_dir)))

    for name in ("_v2-entry-point", "pressure-vessel", "run", "VERSIONS.txt"):
        ro_bind = ("--ro-bind", str(rt / name), str(rt / name))
        assert ro_bind in binds
        assert binds.index(ro_bind) > rt_idx

    platform = rt / "steamrt4_platform_4.0.20261110"
    assert ("--ro-bind", str(platform), str(platform)) not in binds
    assert ("--bind", str(platform), str(platform)) not in binds


def test_existing_runtime_var_shares_writable_runtime_mount(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    umu_dir = home / ".local/share/umu"
    rt = _make_runtime(umu_dir, "steamrt4", with_var=True)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    var_dir = rt / "var"
    assert ("--bind", str(rt), str(rt)) in binds
    # var must NOT be separately mounted (would break hard links into *_platform_*/files)
    # and must NOT be overlaid read-only.
    assert ("--bind", str(var_dir), str(var_dir)) not in binds
    assert ("--ro-bind", str(var_dir), str(var_dir)) not in binds


def test_owned_runtime_dir_is_bound_writable_with_ro_tool_overlays(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    owned_base = home / ".local/share/nadare/umu-runtime"
    rt = _make_runtime(owned_base / "umu", "steamrt4", with_var=True)
    env["UMU_FOLDERS_PATH"] = str(owned_base)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    rt_idx = binds.index(("--bind", str(rt), str(rt)))
    assert rt_idx > binds.index(("--ro-bind", str(owned_base), str(owned_base)))
    for name in ("_v2-entry-point", "pressure-vessel", "run", "VERSIONS.txt"):
        ro_bind = ("--ro-bind", str(rt / name), str(rt / name))
        assert ro_bind in binds
        assert binds.index(ro_bind) > rt_idx
    assert ("--ro-bind", str(rt / "var"), str(rt / "var")) not in binds
    assert (
        "--ro-bind",
        str(rt / "steamrt4_platform_4.0.20261110"),
        str(rt / "steamrt4_platform_4.0.20261110"),
    ) not in binds


def test_non_runtime_subdir_is_not_bound_writable(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    umu_dir = home / ".local/share/umu"
    other = umu_dir / "compatibilitytools"
    other.mkdir()

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    assert ("--bind", str(other), str(other)) not in binds


def test_symlinked_runtime_dir_is_skipped(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    outside = _make_runtime(tmp_path / "outside", "steamrt4")
    umu_dir = home / ".local/share/umu"
    link_rt = umu_dir / "steamrt4"
    link_rt.symlink_to(outside)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    writable_dsts = [Path(dst) for flag, _src, dst in _binds(argv) if flag == "--bind"]

    assert all(not dst.is_relative_to(outside) for dst in writable_dsts)
    assert all(not dst.is_relative_to(link_rt) for dst in writable_dsts)


def test_symlink_and_non_dir_platform_name_inside_runtime(tmp_path: Path) -> None:
    home, prefix, env = _setup_home(tmp_path)
    umu_dir = home / ".local/share/umu"
    rt = _make_runtime(umu_dir, "steamrt4")
    dangling = rt / "dangling-link"
    dangling.symlink_to(rt / "does-not-exist")
    platform_file = rt / "note_platform_info.txt"
    platform_file.write_text("info\n")

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    # Dangling/symlinked entries are skipped so bwrap never fails on them.
    assert all(dst != str(dangling) for _flag, _src, dst in binds)
    # Only *_platform_* directories stay writable; regular files with that name are ro-bound.
    assert ("--ro-bind", str(platform_file), str(platform_file)) in binds


def test_symlinked_umu_folder_aliases_runtime_writable_and_entries_ro(tmp_path: Path) -> None:
    home = tmp_path / "home" / "user"
    prefix = home / ".local/share/nadare/profiles/g/prefix"
    prefix.mkdir(parents=True)
    disk_umu = tmp_path / "disk" / "umu"
    _make_runtime(disk_umu, "steamrt4", with_var=True)
    written_umu = home / ".local/share/umu"
    written_umu.parent.mkdir(parents=True, exist_ok=True)
    written_umu.symlink_to(disk_umu)
    env = {"HOME": str(home), "XDG_DATA_HOME": str(home / ".local/share")}

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    real_rt = disk_umu / "steamrt4"
    alias_rt = written_umu / "steamrt4"
    assert ("--bind", str(real_rt), str(real_rt)) in binds
    assert ("--bind", str(real_rt), str(alias_rt)) in binds
    alias_rt_idx = binds.index(("--bind", str(real_rt), str(alias_rt)))
    assert alias_rt_idx > binds.index(("--ro-bind", str(disk_umu), str(written_umu)))

    for name in ("_v2-entry-point", "pressure-vessel", "run", "VERSIONS.txt"):
        real_ro = ("--ro-bind", str(real_rt / name), str(real_rt / name))
        alias_ro = ("--ro-bind", str(real_rt / name), str(alias_rt / name))
        assert real_ro in binds
        assert alias_ro in binds
        assert binds.index(alias_ro) > alias_rt_idx

    for keep_rw in ("var", "steamrt4_platform_4.0.20261110"):
        assert ("--ro-bind", str(real_rt / keep_rw), str(real_rt / keep_rw)) not in binds
        assert ("--ro-bind", str(real_rt / keep_rw), str(alias_rt / keep_rw)) not in binds


def test_every_writable_bind_under_umu_root_is_lock_or_runtime_with_ro_overlays(
    tmp_path: Path,
) -> None:
    """Layout E invariant (#2012).

    Every writable bind under a umu root must be ``umu.lock`` or a real runtime dir, and every
    top-level entry of each runtime dir except ``var`` and ``*_platform_*`` folders must be bound
    read-only AFTER the runtime dir's writable bind so ``<rt>/pressure-vessel`` is an EBUSY
    read-only mount point.
    """
    home, prefix, env = _setup_home(tmp_path)
    shared_umu = home / ".local/share/umu"
    rt3 = _make_runtime(shared_umu, "steamrt3", with_var=True)
    rt4 = _make_runtime(shared_umu, "steamrt4", with_var=False)
    (shared_umu / "compatibilitytools").mkdir()
    owned_base = home / ".local/share/nadare/umu-runtime"
    owned_rt4 = _make_runtime(owned_base / "umu", "steamrt4", with_var=True)
    env["UMU_FOLDERS_PATH"] = str(owned_base)

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)
    writable_dsts = [Path(dst) for flag, _src, dst in binds if flag == "--bind"]

    allowed = {
        shared_umu / "umu.lock",
        rt3,
        rt4,
        owned_base / "umu" / "umu.lock",
        owned_rt4,
    }
    under_umu = {
        dst
        for dst in writable_dsts
        if dst.is_relative_to(shared_umu) or dst.is_relative_to(owned_base)
    }
    assert under_umu == allowed

    for rt in (rt3, rt4, owned_rt4):
        rt_idx = binds.index(("--bind", str(rt), str(rt)))
        for child in rt.iterdir():
            is_kept_rw = child.name == "var" or (
                fnmatch.fnmatchcase(child.name, "*_platform_*") and child.is_dir()
            )
            ro_entry = ("--ro-bind", str(child), str(child))
            if is_kept_rw:
                assert ro_entry not in binds
            else:
                assert ro_entry in binds
                assert binds.index(ro_entry) > rt_idx


def test_writable_paths_cannot_produce_apparmor_glob_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why #2012 stays closed against ``userns.profile_text()``'s AppArmor glob.

    - ``<umu>/*/pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap`` needs a folder directly
      in the umu root, which is read-only (no ``<umu>/evil`` can be created).
    - The existing ``<rt>/pressure-vessel`` is overlaid read-only after ``<rt>``'s writable bind,
      so it is a read-only mount point (cannot be written, renamed or replaced: EBUSY).
    - Anything created deeper inside the writable runtime dir (``<rt>/x/pressure-vessel/...``,
      ``<rt>/var/pressure-vessel/...``) has an extra path segment that ``*`` does not match.
    """
    home, prefix, env = _setup_home(tmp_path)
    shared_umu = home / ".local/share/umu"
    rt4 = _make_runtime(shared_umu, "steamrt4", with_var=True)
    owned_base = home / ".local/share/nadare/umu-runtime"
    owned_rt4 = _make_runtime(owned_base / "umu", "steamrt4", with_var=True)
    env["UMU_FOLDERS_PATH"] = str(owned_base)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    patterns = _apparmor_attachments(userns.profile_text(), home)
    assert patterns

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)
    writable_dsts = [Path(dst) for flag, _src, dst in binds if flag == "--bind"]

    # Sanity check: the real srt-bwrap paths match the AppArmor glob AND are effectively read-only.
    for real_rt in (rt4, owned_rt4):
        real_srt = real_rt / "pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap"
        assert any(_matches_one_segment_glob(real_srt, pat) for pat in patterns)
        assert _effective_bind_flag(binds, real_srt) == "--ro-bind"

    # A sibling <umu>/evil/... matches the glob, so it must NOT be writable.
    for root in (shared_umu, owned_base / "umu"):
        evil = root / "evil/pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap"
        assert any(_matches_one_segment_glob(evil, pat) for pat in patterns)
        assert _effective_bind_flag(binds, evil) == "--ro-bind"

    # Any path a game can create inside any writable directory bind cannot match the AppArmor glob
    # unless it is covered by a later --ro-bind (e.g. <rt>/pressure-vessel). Regular-file binds
    # like umu.lock cannot hold child paths.
    suffix = Path("pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap")
    for writable in writable_dsts:
        if writable.is_file() and not writable.is_symlink():
            continue
        candidates = [
            writable / suffix,
            writable / "x" / suffix,
            writable / "var" / suffix,
            writable / "steamrt4_platform_4.0.20261110" / suffix,
        ]
        for candidate in candidates:
            if any(_matches_one_segment_glob(candidate, pat) for pat in patterns):
                assert _effective_bind_flag(binds, candidate) == "--ro-bind", (
                    f"writable path {candidate} matches AppArmor glob"
                )

    # Specifically confirm deeper paths under <rt> do not match the single-segment glob.
    for real_rt in (rt4, owned_rt4):
        for deeper in (
            real_rt / "x" / suffix,
            real_rt / "var" / suffix,
            real_rt / "steamrt4_platform_4.0.20261110" / suffix,
        ):
            assert not any(_matches_one_segment_glob(deeper, pat) for pat in patterns)


def _make_wine_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[generic_wine.WineBackend, list[list[str]]]:
    ctx = make_context(
        tmp_path,
        "wine",
        {
            "prefix": str(tmp_path / "pfx"),
            "install_dir": str(tmp_path / "game"),
            "secure_mode": True,
        },
    )
    backend = generic_wine.WineBackend(ctx)
    ran: list[list[str]] = []

    def fake_stream(argv, _env, on_line=None, cancel=None, before_stop=None):
        ran.append(list(argv))
        return 0

    monkeypatch.setattr(generic_wine, "stream", fake_stream)
    return backend, ran


def test_runtime_before_sandbox_downloads_missing_variant_when_another_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned_base = tmp_path / "umu-runtime"
    srt3 = owned_base / "umu/steamrt3/pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap"
    srt3.parent.mkdir(parents=True)
    srt3.write_text("#!/bin/sh\n")

    proton = tmp_path / "GE-Proton10"
    proton.mkdir()
    (proton / "toolmanifest.vdf").write_text('"manifest"\n{\n  "require_tool_appid" "4183110"\n}\n')

    backend, ran = _make_wine_backend(tmp_path, monkeypatch)
    monkeypatch.setattr(umu, "runtime_downloaded", lambda executable=None: True)

    backend._runtime_before_sandbox(
        ["/usr/bin/umu-run", "game.exe"],
        {"PROTONPATH": str(proton), "UMU_FOLDERS_PATH": str(owned_base)},
    )
    assert ran == [["/usr/bin/umu-run", ""]]


def test_runtime_before_sandbox_skips_when_required_variant_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned_base = tmp_path / "umu-runtime"
    srt4 = owned_base / "umu/steamrt4/pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap"
    srt4.parent.mkdir(parents=True)
    srt4.write_text("#!/bin/sh\n")

    proton = tmp_path / "GE-Proton10"
    proton.mkdir()
    (proton / "toolmanifest.vdf").write_text('"manifest"\n{\n  "require_tool_appid" "4183110"\n}\n')

    backend, ran = _make_wine_backend(tmp_path, monkeypatch)
    monkeypatch.setattr(umu, "runtime_downloaded", lambda executable=None: False)

    backend._runtime_before_sandbox(
        ["/usr/bin/umu-run", "game.exe"],
        {"PROTONPATH": str(proton), "UMU_FOLDERS_PATH": str(owned_base)},
    )
    assert ran == []


def test_runtime_before_sandbox_logs_when_variant_unknown_and_runtime_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    proton = tmp_path / "CustomProton"
    proton.mkdir()
    backend, ran = _make_wine_backend(tmp_path, monkeypatch)
    monkeypatch.setattr(umu, "runtime_downloaded", lambda executable=None: True)

    with caplog.at_level(logging.INFO, logger="nadare.core.sandboxed"):
        backend._runtime_before_sandbox(
            ["/usr/bin/umu-run", "game.exe"],
            {"PROTONPATH": str(proton)},
        )

    assert ran == []
    assert any("Steam Runtime" in rec.getMessage() for rec in caplog.records)


def test_umu_install_marker_stays_writable_in_the_runtime_mount(tmp_path: Path) -> None:
    """Offline, umu rewrites ``.installed.ok`` by renaming a temp file over it: a read-only
    bind of the marker makes that rename fail with EBUSY and umu quits."""
    home, prefix, env = _setup_home(tmp_path)
    rt = _make_runtime(home / ".local/share/umu", "steamrt4")
    (rt / ".installed.ok").write_text("ok\n")
    (rt / ".installed.ok.tmp").write_text("ok\n")

    argv, _wrapped_env = gamesandbox.wrap(["umu-run", "game.exe"], env, prefix=prefix, home=home)
    binds = _binds(argv)

    assert ("--bind", str(rt), str(rt)) in binds
    for name in (".installed.ok", ".installed.ok.tmp"):
        assert _effective_bind_flag(binds, rt / name) == "--bind"
    assert _effective_bind_flag(binds, rt / "pressure-vessel") == "--ro-bind"
