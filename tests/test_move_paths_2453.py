# SPDX-License-Identifier: GPL-3.0-or-later
"""The records written by a finished install must survive all ways to move it."""

import ast
import json
from copy import deepcopy
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.core import (
    artwork,
    backends,
    directdl,
    gamefinder,
    importmove,
    libraries,
    location,
    pairedstorage,
    paths,
    prefixmove,
    psoguard,
    relink,
    relocate,
    sandboxpaths,
    shadercache,
    storage,
)
from nadare.core.sources import silverpalace_rhi

KIND = "direct-silverpalace"


def _folders(home):
    return {"prefix": str(home / "prefix"), "install_dir": str(home / "install")}


def _profile(home):
    (home / "prefix/drive_c").mkdir(parents=True)
    (home / "install").mkdir()
    return {
        "backend": KIND,
        "title": "Silver Palace",
        **_folders(home),
        "owned_trees": ["install_dir", "prefix"],
        "owned_paths": _folders(home),
        "installed_prefix": str(home / "prefix"),
    }


def test_silver_palace_after_sync(tmp_path):
    home = paths.profiles_dir() / "silverpalace"
    profile = _profile(home)
    profile.update(
        installed_paths=_folders(home),
        hero=str(tmp_path / "covers/wide.webp"),
        custom_background="",
        art_source={"hero": "official"},
        extra={},
        runner="auto",
        launch_mode="direct",
        last_played="2026-12-11",
        favourite=False,
        remember_me=False,
        secure_mode=False,
        hold_override="",
        added_at="2026-12-11",
    )
    location.refresh_record(profile, home.name)
    libraries.write_manifest(profile, home)
    (home / shadercache.VERSIONS_FILE).write_text("{}")
    (home / "silverpalace").mkdir()
    assert relink.managed_home(profile) == home
    new = tmp_path / "library/Nadare/Silver Palace"
    new.parent.mkdir(parents=True)
    relocate.move_tree(home, new)
    before = deepcopy(profile)
    plan = relink.plan_home_move(profile, new)
    assert profile == before
    relink.apply(profile, plan)
    assert profile["installed_paths"] == profile["owned_paths"] == _folders(new)
    assert location.record_is_current(profile) and profile["location"]["folder"] == str(new)
    assert str(home) not in json.dumps(profile)


@pytest.mark.parametrize(
    "kind,cache,file",
    [
        (KIND, "silverpalace", ""),
        (KIND, "sp-shim-12345678", "sp_handoff.exe"),
        ("direct-nte", "nte", "NTE_setup.exe"),
        ("direct-tof", "tof", "ToF_setup.exe"),
        ("direct-strinova", "strinova", "Strinova_Launcher_setup.exe"),
        ("direct-endfield", "shim", "Games.exe"),
        ("direct-endfield", "pso-backup", "vulkan_pso_cache.bin"),
        ("direct-endfield", "pso-backup", "vulkan_pso_cache.bin" + psoguard.RETURNS_SUFFIX),
    ],
)
def test_only_known_launcher_cache_entries_move(kind, cache, file, tmp_path):
    home = paths.profiles_dir() / "game"
    profile = dict(_profile(home), backend=kind)
    folder = home / cache
    folder.mkdir()
    if file:
        (folder / file).touch()
    assert relink.managed_home(profile) == home
    (folder / "notes").touch()
    assert relink.managed_home(profile) is None
    folder.rename(tmp_path / "other")
    (tmp_path / "other/notes").unlink()
    folder.symlink_to(tmp_path / "other")
    assert relink.managed_home(profile) is None


def test_endfield_restores_the_cache_after_a_whole_move(tmp_path, monkeypatch):
    from nadare.backends.direct import DirectBackend

    kind = "direct-endfield"
    home = paths.profiles_dir() / "test"
    ctx = make_context(tmp_path, kind, dict(_profile(home), backend=kind))
    (home / "prefix/drive_c/users/steamuser").mkdir(parents=True)
    backup = home / "pso-backup/vulkan_pso_cache.bin"
    backup.parent.mkdir()
    backup.write_bytes(b"last good copy")
    new = tmp_path / "library/Nadare/Endfield"
    new.parent.mkdir(parents=True)
    home.rename(new)
    relink.apply(ctx.profile, relink.plan_home_move(ctx.profile, new))
    monkeypatch.setattr(DirectBackend, "launch", lambda self: 0)
    backend = backends.get(kind)(ctx)
    backend.launch()
    assert psoguard.endfield_cache(backend.prefix()).read_bytes() == b"last good copy"


def test_paths_beside_a_rebuilt_prefix(tmp_path):
    home = paths.profiles_dir() / "game"
    profile = _profile(home)
    backup = prefixmove.backup_path(home / "prefix")
    backup.mkdir()
    assert relink.managed_home(profile) is None
    profile["prefix_backups"] = [str(backup)]
    profile["extra"] = {"install_dir": profile.pop("install_dir")}
    profile["cover"] = str(home / "install/cover.jpg")
    profile[silverpalace_rhi.RESTORE_KEY] = {"folder": str(home / "install"), "before": "keep"}
    storage.mark_removed_here(profile, home / "prefix")
    storage.mark_removed_here(profile, tmp_path / "external")
    assert relink.managed_home(profile) == home
    new = tmp_path / "new"
    home.rename(new)
    relink.apply(profile, relink.plan_home_move(profile, new))
    assert profile["prefix_backups"] == [str(new / backup.name)]
    assert profile["extra"]["install_dir"] == str(new / "install")
    assert profile["cover"] == str(new / "install/cover.jpg")
    assert profile[silverpalace_rhi.RESTORE_KEY] == {
        "folder": str(new / "install"),
        "before": "keep",
    }
    assert profile[storage.REMOVED_HERE_KEY] == [str(tmp_path / "external")]


@pytest.mark.parametrize("ours", [True, False])
def test_prefix_only_and_accepted_sibling(tmp_path, ours):
    home, new = tmp_path / "old", tmp_path / "new"
    profile = _profile(home)
    profile["installed_paths"] = _folders(home)
    profile["extra"] = {"hero": str(home / "prefix/hero.png")}
    new.mkdir()
    (home / "prefix").rename(new / "prefix")
    (new / "install").mkdir()
    plan = relink.plan_relink(profile, new / "prefix", made_by_nadare=ours)
    assert plan.changes["installed_paths"] == dict(_folders(home), prefix=str(new / "prefix"))
    assert plan.changes["extra"]["hero"] == str(new / "prefix/hero.png")
    assert profile["installed_paths"] == _folders(home)
    if not ours:
        plan = relink.follow_install(profile, plan, plan.sibling_install)
        assert plan.changes["installed_paths"] == _folders(new)
        assert not plan.changes["owned_paths"] and "installed_prefix" not in plan.changes


def test_nested_install_follows_prefix_without_inventing_evidence(tmp_path):
    old, new = tmp_path / "gone", tmp_path / "prefix"
    (new / "drive_c/game").mkdir(parents=True)
    install = str(old / "drive_c/game")
    profile = {
        "prefix": str(old),
        "install_dir": install,
        "installed_paths": {"install_dir": install},
        "silverpalace_engine_rhi": {"folder": install},
    }
    changes = relink.plan_relink(profile, new).changes
    assert changes["installed_paths"] == {"install_dir": str(new / "drive_c/game")}
    assert changes["silverpalace_engine_rhi"]["folder"] == str(new / "drive_c/game")


@pytest.mark.parametrize("legacy", [True, False])
def test_relink_uses_the_backends_effective_prefix(tmp_path, legacy):
    old = tmp_path / "legacy" if legacy else paths.profiles_dir() / "test/prefix"
    new = tmp_path / "picked"
    (new / "drive_c/game").mkdir(parents=True)
    profile = {
        "backend": KIND,
        "extra": {"wineprefix": str(old)} if legacy else {},
        "installed_paths": {"prefix": str(old), "install_dir": str(old / "drive_c/game")},
    }
    plan = relink.plan_relink(profile, new, name="test")
    assert plan.changes["installed_paths"] == {
        "prefix": str(new),
        "install_dir": str(new / "drive_c/game"),
    }
    if legacy:
        assert plan.changes["extra"]["wineprefix"] == str(new)
    profile["install_dir"] = str(old / "drive_c/game")
    ctx = make_context(tmp_path, KIND, profile)
    copy = gamefinder.Copy(
        new.parent,
        None,
        new / "drive_c/game",
        new,
        (),
        None,
        complete=True,
        recorded=False,
        from_manifest=False,
        kind=KIND,
    )
    gamefinder.use(ctx.config, ctx.name, copy)
    assert ctx.profile["installed_paths"] == plan.changes["installed_paths"]


def test_import_and_drive_repair(tmp_path):
    old, new = tmp_path / "gone", tmp_path / "new"
    _profile(new)
    profile = {"backend": KIND, **_folders(old), "installed_paths": _folders(old)}
    trees = tuple((k, Path(v), Path(_folders(new)[k])) for k, v in _folders(old).items())
    move = importmove.ImportMove(new, trees)
    assert importmove.relink_plan(profile, move).changes["installed_paths"] == _folders(new)
    ctx = make_context(tmp_path, KIND, profile)
    copy = gamefinder.Copy(
        new,
        None,
        new / "install",
        new / "prefix",
        (),
        None,
        complete=True,
        recorded=False,
        from_manifest=False,
        kind=KIND,
    )
    gamefinder.use(ctx.config, ctx.name, copy)
    assert ctx.profile["installed_paths"] == _folders(new)


def test_verified_resume_keeps_evidence_but_does_not_transfer_removal(tmp_path):
    home, new = tmp_path / "old", tmp_path / "new"
    profile = _profile(home)
    profile["installed_paths"] = _folders(home)
    storage.mark_removed_here(profile, home / "prefix")
    relocate.begin_move(profile, home, new)
    home.rename(new)
    relocate.finish_interrupted_moves({"game": profile})
    assert profile["installed_paths"] == _folders(new)
    assert not profile.get(storage.REMOVED_HERE_KEY)


@pytest.mark.parametrize("already_moved", [False, True])
def test_profile_name_migration_keeps_install_evidence_only(tmp_path, already_moved):
    old = paths.profiles_dir() / "old/name"
    new = paths.profiles_dir() / "test"
    profile = _profile(old)
    profile["installed_paths"] = _folders(old)
    storage.mark_removed_here(profile, old / "prefix")
    ctx = make_context(tmp_path, KIND, profile)
    if already_moved:
        old.rename(new)
    ctx.config._migrate_profile_dirs({"old/name": ctx.name})
    assert ctx.profile["installed_paths"] == _folders(new)
    assert not ctx.profile.get(storage.REMOVED_HERE_KEY)


def test_backend_sync_writes_only_classified_paths_and_entries(tmp_path):
    for kind in backends.BUILTIN_BACKENDS:
        cls = backends.get(kind)
        if not hasattr(cls, "_record_synced_version"):
            continue
        home = paths.profiles_dir() / kind
        ctx = make_context(tmp_path, kind, dict(_profile(home), backend=kind), name=kind)
        backend = cls(ctx)
        backend._record_synced_version(
            directdl.Plan(backend.game_tag, "1.2.3", extra={"verification_files": []})
        )
        assert ctx.profile["installed_paths"] == _folders(home), kind
        for key, value in ctx.profile.items():
            if str(home) in json.dumps(value):
                assert key in relink.PROFILE_PATHS, (kind, key)
        assert relink.managed_home(ctx.profile) == home, (kind, list(home.iterdir()))


def test_path_options_and_artwork_are_classified(tmp_path):
    keys = set(artwork.ART_KEYS) | set(artwork.KIND_KEYS.values())
    keys.update(key for key, _ in sandboxpaths.TABLES)
    for kind in backends.BUILTIN_BACKENDS:
        keys.update(
            opt.key
            for opt in backends.get(kind).options
            if opt.kind.startswith("path_") or opt.kind in ("args", "env")
        )
    assert not keys.difference(relink.PROFILE_PATHS)

    home = paths.profiles_dir() / "game"
    profile = _profile(home)
    files = {"icon", "manifest_index", "manifest_file", "media_file"}
    profile["extra"] = {key: str(home / "install" / key) for key in files}
    assert relink.managed_home(profile) == home
    new = tmp_path / "moved"
    home.rename(new)
    plan = relink.plan_home_move(profile, new)
    assert plan.changes["extra"] == {key: str(new / "install" / key) for key in files}


def _profile_folder(expr, aliases):
    text = ast.unparse(expr)
    return text in aliases or (
        text != "paths.data_dir()"
        and text.endswith(("data_dir()", "data_path()", "profiles_dir() / name"))
    )


def test_backend_writers_are_classified():
    """Also catch launch-only writes the offline sync above cannot exercise."""
    root = Path(backends.__file__).parents[1]
    non_paths = {
        "direct_start",
        "gfl2_voice",
        "graphics_api_removed_seen",
        "nm_device_key",
        "remember_me",
    }
    constants = {
        "INSTALLED_PREFIX_KEY": "installed_prefix",
        "storage.INSTALLED_PATHS_KEY": storage.INSTALLED_PATHS_KEY,
        "pairedstorage.LAYOUT_KEY": pairedstorage.LAYOUT_KEY,
        "storage.REMOVED_HERE_KEY": storage.REMOVED_HERE_KEY,
        "DIRECT_OPTION": "direct_start",
        "REMOVED_SEEN_KEY": "graphics_api_removed_seen",
        "silverpalace_rhi.RESTORE_KEY": silverpalace_rhi.RESTORE_KEY,
    }
    # These are looked up by profile name. Moving them would strand persistent state.
    stationary = {
        "auth",
        "stub",
        "session.json",
        "nikke-session",
        "czn_qr.png",
        "published-version.json",
        "silverpalace-device-id.txt",
        "silverpalace-adapter-mac.txt",
    }
    files = list((root / "backends").rglob("*.py"))
    files += list((root / "core").glob("*launcher.py"))
    files += [root / "core" / name for name in ("endfield_shim.py", "silverpalace_direct.py")]
    for source in files:
        tree = ast.parse(source.read_text())
        names = dict(constants)
        aliases = {"data_dir", "Path(data_dir)"}

        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                value = node.value
                if isinstance(value, ast.Call) and _profile_folder(value, aliases):
                    aliases.add(ast.unparse(node.targets[0]))
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    names[ast.unparse(node.targets[0])] = value.value
                elif isinstance(value, ast.Attribute) and ast.unparse(value) in constants:
                    names[ast.unparse(node.targets[0])] = constants[ast.unparse(value)]
        for node in ast.walk(tree):
            key = entry = None
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                func = ast.unparse(node.func)
                if func.endswith(("ctx.set", "profile.setdefault")):
                    key = node.args[0]
                if func.endswith("profile.update"):
                    keys = {kw.arg for kw in node.keywords}
                    for arg in node.args:
                        assert isinstance(arg, ast.Dict), (source.name, node.lineno)
                        keys.update(ast.literal_eval(k) for k in arg.keys)
                    assert keys <= relink.PROFILE_PATHS.keys() | non_paths, (
                        source.name,
                        node.lineno,
                        keys,
                    )
                if func.endswith(".profile_dir"):
                    entry = node.args[0]
                if node.func.attr == "joinpath" and _profile_folder(node.func.value, aliases):
                    entry = node.args[0]
                if node.func.attr == "mkdtemp":
                    kwargs = {kw.arg: kw.value for kw in node.keywords}
                    if "dir" in kwargs and _profile_folder(kwargs["dir"], aliases):
                        entry = kwargs["prefix"]
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
                if ast.unparse(node.value).endswith("profile"):
                    key = node.slice
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if _profile_folder(node.left, aliases):
                    entry = node.right
            for expr, known in (
                (key, relink.PROFILE_PATHS.keys() | non_paths),
                (entry, relink.CACHE_FILES.keys() | stationary | {"prefix", "install"}),
            ):
                if expr is None:
                    continue
                if ast.unparse(expr) == "spec.cache_subdir":
                    from nadare.core import nte_launcher

                    for spec in (nte_launcher._nte_spec(), nte_launcher._tof_spec()):
                        assert spec.cache_name in relink.CACHE_FILES[spec.cache_subdir][1]
                    continue
                name = (
                    expr.value if isinstance(expr, ast.Constant) else names.get(ast.unparse(expr))
                )
                assert name in known, (source.name, node.lineno, ast.unparse(expr), name)
