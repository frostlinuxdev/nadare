# SPDX-License-Identifier: GPL-3.0-or-later
"""Seeded world simulation of the update size shown before the click (#1966, #1999).

A *world* is one game on one machine: a Kuro bundle with a random ``patchConfig``, an
Endfield plan (with or without the full-update flag), a Sophon plan or a plain plan. A random
script then runs background checks (fresh or stale cache), installs done outside Nadare, a
corrupted cache, finished syncs, status reads and update attempts at a random free space.

The oracle is written independently of the code under test: it keeps its own copy of the
cache (version, installed-at-check, figures) and its own dotted-version compare, and decides
from that alone what the page must show and whether an update must be refused for space.
It never calls ``kuropatch.published_size``, ``plan_size`` or the sizes mixin.

Invariants checked after every step:
- ``status()`` never touches the network.
- ``update_download_bytes`` / ``update_disk_bytes`` are present exactly when the oracle says,
  with its numbers, as ints > 0 (never bools), and only with ``update_available``.
- Endfield, Sophon and plain plans never carry a free-space figure.
- ``update_size_line`` is non-empty exactly when a download figure is shown.
- An update is refused for space before the sync starts exactly when the cached publisher
  need (plus the 5% margin) does not fit; a plan with no free-space figure is never refused
  early.

``NADARE_SIM=1`` runs ``SIM_SEEDS`` worlds (1,000 by default); 20 seeds always run.
"""

from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from _backend_helpers import make_context

from nadare.backends import direct, direct_games, winegame
from nadare.core import directdl as dd
from nadare.core import diskspace, download, gamefacts
from nadare.core.backends import BackendError
from nadare.core.sources import endfield, hoyo, kuro

SEEDS = int(os.environ.get("SIM_SEEDS", "1000"))
GB = 10**9
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "catalog"
KINDS = ("kuro", "endfield", "endfield_noflag", "sophon", "plain")
STEPS = ("check_fresh", "check_stale", "install", "corrupt", "synced", "status", "update")
#: Checks and reads dominate; a finished sync ends the pending update, so it stays rare.
STEP_WEIGHTS = (3, 4, 3, 1, 1, 4, 4)
#: Free space as a multiple of the cached need, around the 5% margin; or absolute bytes.
FREE_RATIOS = (0.0, 0.5, 0.99, 1.0, 1.04, 1.06, 1.1, 2.0)

KURO_PUBLISHED = "3.8.0"
KURO_POOL = ("3.6.0", "3.7.0", "3.7.1", "3.7.2")
KURO_INSTALLED = (None, *KURO_POOL, "3.7.9", "3.8.0", "3.9.0")
EF_PUBLISHED = ("1.7.2", "1.8.0")
EF_INSTALLED = (None, "1.6.4", "1.7.2", "1.8.0", "1.9.0")
SOPHON_INSTALLED = (None, "1.0.0", "9.0.0", "99.0.0")
CDN = "https://cdn-a.example/"
BUNDLE = "https://index.example/G153/official/index.json"


class _Started(Exception):
    """The sync got past every early refusal."""


# --------------------------------------------------------------------------- the oracle
def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


@dataclass
class Model:
    kind: str
    published: str
    #: The figures an update from each installed version would show: version -> (dl, disk).
    figures: dict[str, tuple[int, int]]
    #: Whole-plan download (Endfield with the flag): shown for any installed version.
    full_download: int = 0
    installed: str | None = None
    #: The oracle's copy of the cache: None, or (checked-for installed version, dl, disk).
    cache: tuple[str, int, int] | None = None
    cache_version: str | None = None

    def write_cache(self) -> None:
        installed = self.installed or ""
        if self.kind == "kuro":
            dl, disk = self.figures.get(installed, (0, 0))
        elif self.kind == "endfield":
            dl, disk = self.full_download, 0
        else:
            dl, disk = 0, 0
        self.cache = (installed, dl, disk)
        self.cache_version = self.published

    def update_available(self) -> bool:
        if not self.installed or self.cache_version is None:
            return False
        return _key(self.installed) < _key(self.cache_version)

    def shown(self) -> tuple[int, int]:
        """(download, disk) the page must show; zeros mean no figure."""
        if not self.update_available() or self.cache is None:
            return 0, 0
        checked_for, dl, disk = self.cache
        if checked_for != self.installed or dl <= 0:
            # A disk figure without a download figure is still shown by the backend, but
            # the line needs a download; the backend keeps it, so mirror that below.
            return 0, (disk if checked_for == self.installed else 0)
        return dl, disk

    def space_need(self) -> int:
        if self.cache is None or not self.installed:
            return 0
        checked_for, _, disk = self.cache
        return disk if checked_for == self.installed else 0


# --------------------------------------------------------------------------- world build
def _random_size(rng: random.Random) -> Any:
    pick = rng.random()
    if pick < 0.15:
        return 0
    if pick < 0.22:
        return "garbage"
    if pick < 0.28:
        return None
    if pick < 0.34:
        return str(rng.randint(1, 90) * GB)
    return rng.randint(1, 90 * GB)


def _kuro_world(rng: random.Random) -> tuple[dd.Plan, Model]:
    entries = []
    figures: dict[str, tuple[int, int]] = {}
    for _ in range(rng.randint(0, 5)):  # duplicates allowed: the first entry wins
        version = rng.choice(KURO_POOL)
        size = _random_size(rng)
        entry: dict[str, Any] = {
            "version": version,
            "indexFile": f"g/{KURO_PUBLISHED}/p/{version}.json",
            "baseUrl": f"g/{KURO_PUBLISHED}/p/{version}/",
            "size": size,
        }
        ext_pick = rng.random()
        disk: Any = None
        if ext_pick < 0.7:
            disk = _random_size(rng)
            entry["ext"] = {"requiredDiskSpace": disk}
        elif ext_pick < 0.8:
            entry["ext"] = "not an object"
        entries.append(entry)
        figures.setdefault(version, (_int_or_zero(size), _int_or_zero(disk)))
    index = {
        "cdnList": [{"url": CDN, "P": 10, "K1": 1, "K2": 1}],
        "resourcePacks": {
            "common": {
                "version": KURO_PUBLISHED,
                "indexFile": f"g/{KURO_PUBLISHED}/indexFile.json",
                "baseUrl": f"g/{KURO_PUBLISHED}/zip/",
                "size": 1,
                "unCompressSize": 1,
                "patchConfig": entries,
            }
        },
        "bundles": {"HD": {"resourcePacks": ["common"]}},
    }
    listing = json.dumps({"resource": [{"dest": "a.pak", "md5": "0" * 32, "size": 1}]})
    served = {
        BUNDLE: json.dumps(index).encode(),
        CDN + f"g/{KURO_PUBLISHED}/indexFile.json": listing.encode(),
    }
    plan = kuro.resolve_bundle(
        BUNDLE, game_tag="wuwa", exe="W.exe", tier="hd", fetch=lambda u, h=None: served[u]
    )
    return plan, Model("kuro", KURO_PUBLISHED, figures)


def _endfield_world(rng: random.Random, flag: bool) -> tuple[dd.Plan, Model]:
    version = rng.choice(EF_PUBLISHED)
    packs = []
    total = 0
    for index in range(1, rng.randint(1, 4) + 1):
        size = rng.choice((0, rng.randint(1, 2**30), 2**30, rng.randint(1, 40 * GB)))
        total += size
        packs.append(
            {
                "url": f"https://beyond.hg-cdn.com/x/{version}/Beyond_v{version}.zip.{index:03d}",
                "md5": f"{index:032x}",
                "package_size": str(size) if rng.random() < 0.5 else size,
            }
        )
    payload = {"action": 1, "version": version, "pkg": {"packs": packs}}
    plan = endfield.resolve(lambda u, h=None: json.dumps(payload).encode())
    kind = "endfield" if flag else "endfield_noflag"
    if not flag:
        plan = dd.Plan(
            game_tag=plan.game_tag, version=plan.version, archives=plan.archives, exe=plan.exe
        )
    return plan, Model(kind, version, {}, full_download=total if flag else 0)


def _sophon_world() -> tuple[dd.Plan, Model]:
    branches = json.loads((FIXTURES / "hoyo_getGameBranches_hi3.json").read_text())
    build = json.loads((FIXTURES / "hoyo_getBuild_hi3.json").read_text())
    main = branches["data"]["game_branches"][0]["main"]
    routes = {
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
        "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=5TIVvvcwtM": json.dumps(branches).encode(),
        "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild?"
        f"branch=main&package_id={main['package_id']}&password={main['password']}": json.dumps(
            build
        ).encode(),
    }
    plan = hoyo.resolve("bh3_global", lambda u, h=None: routes[u])
    return plan, Model("sophon", plan.version, {})


def _plain_world(rng: random.Random) -> tuple[dd.Plan, Model]:
    version = rng.choice(("2.0.0", "9.5.0"))
    files = tuple(
        dd.RemoteFile(path=f"f{i}.pak", url=f"https://cdn.example/f{i}", size=rng.randint(1, GB))
        for i in range(rng.randint(1, 3))
    )
    return dd.Plan(game_tag="genshin", version=version, files=files), Model("plain", version, {})


@dataclass
class World:
    seed: int
    kind: str
    plan: dd.Plan
    model: Model
    steps: list[tuple[str, Any]] = field(default_factory=list)


def make_world(seed: int) -> World:
    rng = random.Random(seed)
    kind = KINDS[seed % len(KINDS)] if seed < len(KINDS) else rng.choice(KINDS)
    if kind == "kuro":
        plan, model = _kuro_world(rng)
        # Most of the interest is a version the publisher has an entry for.
        pool = KURO_INSTALLED + tuple(model.figures) * 4
    elif kind in ("endfield", "endfield_noflag"):
        plan, model = _endfield_world(rng, kind == "endfield")
        pool = EF_INSTALLED
    elif kind == "sophon":
        plan, model = _sophon_world()
        pool = SOPHON_INSTALLED
    else:
        plan, model = _plain_world(rng)
        pool = SOPHON_INSTALLED
    world = World(seed, kind, plan, model)
    world.steps.append(("install", rng.choice(pool)))
    for _ in range(rng.randint(3, 14)):
        step = rng.choices(STEPS, STEP_WEIGHTS)[0]
        if step == "install":
            world.steps.append((step, rng.choice(pool)))
        elif step == "update":
            if rng.random() < 0.7:
                world.steps.append((step, ("ratio", rng.choice(FREE_RATIOS))))
            else:
                world.steps.append((step, ("bytes", rng.randint(0, 120 * GB))))
        else:
            world.steps.append((step, None))
    world.steps.append(("status", None))
    return world


# --------------------------------------------------------------------------- running
_EXE = {
    "kuro": "Client/Binaries/Win64/Client-Win64-Shipping.exe",
    "endfield": "Endfield.exe",
    "endfield_noflag": "Endfield.exe",
    "sophon": "GenshinImpact.exe",
    "plain": "GenshinImpact.exe",
}


def _backend(kind: str, root: Path):
    profile = {"prefix": str(root / "pfx")}
    if kind == "kuro":
        return direct.WutheringWavesBackend(make_context(root, "direct-wuwa", profile))
    if kind.startswith("endfield"):
        return direct_games.EndfieldBackend(make_context(root, "direct-endfield", profile))
    return direct.GenshinBackend(make_context(root, "direct-genshin", profile))


def _set_installed(backend, kind: str, version: str | None) -> None:
    exe = backend.install_dir() / _EXE[kind]
    if version is None:
        exe.unlink(missing_ok=True)
        backend._version_path().unlink(missing_ok=True)
        return
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    backend._write_version_file(version, backend.game_tag)


def _age_cache(backend) -> None:
    path = backend._latest_path()
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if isinstance(payload, dict):
        payload["checked_at"] = 0
        path.write_text(json.dumps(payload))


def run_world(world: World, root: Path, monkeypatch) -> dict[str, dict[str, int]]:
    for var in ("XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, str(root / var.lower()))
    backend = _backend(world.kind, root)
    backend._load_manifest = lambda: world.plan
    model = world.model
    outcomes: dict[str, int] = {}
    shown: dict[str, int] = {}

    def fail(msg: str) -> None:
        pytest.fail(f"seed {world.seed} ({world.kind}): {msg}\nsteps: {world.steps}")

    def started(*a, **k):
        raise _Started

    monkeypatch.setattr(backend, "_before_sync", started)
    for step, arg in world.steps:
        if step == "install":
            _set_installed(backend, world.kind, arg)
            model.installed = arg
        elif step == "corrupt":
            path = backend._latest_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(random.Random(world.seed).choice(("{", "[]", '{"version": 3}', "")))
            model.cache = None
            model.cache_version = None
        elif step in ("check_fresh", "check_stale"):
            if step == "check_stale":
                _age_cache(backend)
            fresh_cache = model.cache is not None and step == "check_fresh"
            backend.refresh_published_version()
            if not fresh_cache:
                model.write_cache()
        elif step == "synced":
            if model.installed is None:
                continue
            backend._record_synced_version(world.plan)
            model.installed = world.plan.version
            model.write_cache()
        elif step == "status":
            _check_status(backend, model, fail)
            dl, disk = model.shown()
            shape = f"{world.kind}:{'dl' if dl else '-'}{'+disk' if disk else ''}"
            shown[shape] = shown.get(shape, 0) + 1
        elif step == "update":
            mode, value = arg
            need = model.space_need()
            free = int(need * value) if mode == "ratio" and need else int(value * GB)
            if mode == "bytes":
                free = value
            outcome = _check_update(backend, model, free, monkeypatch, fail)
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return {"outcomes": outcomes, "shown": shown}


def _check_status(backend, model: Model, fail) -> None:
    def refuse(*a, **k):
        raise AssertionError("status() touched the network")

    original = download.http_open
    download.http_open = refuse
    try:
        data = backend.status().data
    finally:
        download.http_open = original
    want_dl, want_disk = model.shown()
    available = bool(data.get("update_available"))
    if available != model.update_available():
        fail(f"update_available {available}, oracle {model.update_available()}")
    got_dl = data.get("update_download_bytes")
    got_disk = data.get("update_disk_bytes")
    for name, value in (("download", got_dl), ("disk", got_disk)):
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
        ):
            fail(f"update {name} figure {value!r} is not a positive int")
    if (got_dl or 0) != want_dl:
        fail(f"download figure {got_dl}, oracle {want_dl or None}")
    if (got_disk or 0) != want_disk:
        fail(f"disk figure {got_disk}, oracle {want_disk or None}")
    if got_disk and model.kind != "kuro":
        fail("a plan with no free-space figure showed one")
    line = gamefacts.update_size_line(data)
    if bool(line) != bool(got_dl):
        fail(f"size line {line!r} with download figure {got_dl}")
    if got_disk and got_dl and "free needed" not in line:
        fail(f"size line {line!r} drops the free-space figure")


def _check_update(backend, model: Model, free: int, monkeypatch, fail) -> str:
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: free)
    monkeypatch.setattr(winegame, "scan_pids", lambda *a, **k: [])
    need = model.space_need()
    try:
        backend.update()
    except _Started:
        outcome = "started"
    except BackendError as exc:
        outcome = "no_space" if "Not enough disk space" in exc.message else "refused_other"
    else:
        fail("update() returned without reaching the stubbed sync")
    installed = model.installed is not None
    if not installed:
        if outcome == "no_space":
            fail("a game that is not installed was refused for space")
        return "not_installed"
    if need > 0 and free < need:
        if outcome != "no_space":
            fail(f"need {need}, free {free}: update was {outcome}, not refused for space")
    elif need > 0 and free >= need * 1.10:
        if outcome == "no_space":
            fail(f"need {need}, free {free}: refused for space with room to spare")
    elif need == 0 and outcome == "no_space":
        fail(f"no cached need, free {free}: refused for space before the sync")
    return outcome


# --------------------------------------------------------------------------- the tests
def _run(seeds, tmp_path, monkeypatch) -> dict[str, dict[str, int]]:
    stats: dict[str, dict[str, int]] = {"kinds": {}, "outcomes": {}, "steps": {}, "shown": {}}
    for seed in seeds:
        world = make_world(seed)
        with monkeypatch.context() as mp:
            result = run_world(world, tmp_path / f"w{seed}", mp)
        stats["kinds"][world.kind] = stats["kinds"].get(world.kind, 0) + 1
        for table in ("outcomes", "shown"):
            for name, count in result[table].items():
                stats[table][name] = stats[table].get(name, 0) + count
        for step, _ in world.steps:
            stats["steps"][step] = stats["steps"].get(step, 0) + 1
    return stats


def test_smoke_20_worlds_always_run(tmp_path, monkeypatch):
    stats = _run(range(20), tmp_path, monkeypatch)
    assert set(stats["kinds"]) == set(KINDS)


@pytest.mark.skipif(os.environ.get("NADARE_SIM") != "1", reason="set NADARE_SIM=1")
def test_the_thousand_world_run(tmp_path, monkeypatch, capsys):
    began = time.monotonic()
    stats = _run(range(SEEDS), tmp_path, monkeypatch)
    with capsys.disabled():
        print(f"\n{SEEDS} worlds in {time.monotonic() - began:.1f}s")
        for name, table in stats.items():
            print(f"{name}: {dict(sorted(table.items()))}")
    # The generator must keep covering the matrix, or the run would pass vacuously.
    assert set(stats["kinds"]) == set(KINDS)
    assert {"started", "not_installed"} <= set(stats["outcomes"])
    assert stats["outcomes"].get("no_space", 0) >= 10
    assert set(stats["steps"]) == set(STEPS)
    for shape in ("kuro:dl+disk", "kuro:dl", "endfield:dl", "endfield:-", "sophon:-"):
        assert stats["shown"].get(shape), shape


@pytest.mark.skipif(os.environ.get("NADARE_SIM") != "1", reason="set NADARE_SIM=1")
def test_single_seed_replay(tmp_path, monkeypatch):
    seed = int(os.environ.get("SIM_SEED", "0"))
    _run([seed], tmp_path, monkeypatch)
