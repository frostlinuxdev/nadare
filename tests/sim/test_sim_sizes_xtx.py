# SPDX-License-Identifier: GPL-3.0-or-later
"""Adversarial seeded world-simulation test for #1966 (update size figures).

Written by a second model (inkling-2-mini, local) from the spec alone, without seeing
``test_sim_sizes.py``, to break the feature in other ways: per-pack ``+hd-`` installed
versions, hand-written bad cache values, two profiles sharing one cache, a status read
before any check. Its plans are built by hand, so the last test here ties Endfield's real
source to the flag (a mutant dropping it survived the worlds alone).

Each world is a small random scenario: a backend, an installed version, a
background check against a synthetic manifest, then a status read and/or an
update attempt. The oracle is written from the spec, not from the code under
test. No network, no real sleeps, no real games; everything under tmp_path.
"""

from __future__ import annotations

import json
import os
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _backend_helpers import make_context

from nadare.backends import direct, direct_games, winegame
from nadare.core import directdl as dd
from nadare.core import diskspace, kuropatch
from nadare.core.backends import BackendError
from nadare.core.sources import endfield

GB = 10**9
SIM_SEEDS = int(os.environ.get("SIM_SEEDS", "1000"))


class _BeforeSync(Exception):
    pass


def _before_sync_raises():
    raise _BeforeSync()


def _number(value: Any) -> int:
    """The spec's clamping: int(value), else 0, then max(0, ...)."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _rand_size(rng: random.Random) -> Any:
    choice = rng.choice(["int", "str", "bool", "zero", "negative", "huge", "none"])
    if choice == "int":
        return rng.randint(1, 60) * GB
    if choice == "str":
        return str(rng.randint(1, 60) * GB)
    if choice == "bool":
        return True
    if choice == "zero":
        return 0
    if choice == "negative":
        return -5
    if choice == "huge":
        return 10**18
    return None


def _set_xdg(monkeypatch, root: Path) -> None:
    for var in ("XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, str(root / var.lower()))


def _make_backend(kind: str, root: Path, name: str):
    if kind == "kuro":
        return direct.WutheringWavesBackend(
            make_context(root, "direct-wuwa", {"prefix": str(root / "pfx")}, name)
        )
    if kind == "endfield":
        return direct_games.EndfieldBackend(
            make_context(root, "direct-endfield", {"prefix": str(root / "pfx")}, name)
        )
    return direct.GenshinBackend(
        make_context(root, "direct-genshin", {"prefix": str(root / "pfx")}, name)
    )


def _install(backend, version: str) -> None:
    backend.install_dir().mkdir(parents=True, exist_ok=True)
    backend._write_version_file(version, backend.game_tag)
    try:
        target = backend.direct_target()
    except Exception:
        return
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"MZ")


def _kuro_packs(rng: random.Random, installed: str, plus_case: bool):
    if plus_case:
        pack_names = ["hd"]
        entry_version = "1.0.1"
    else:
        pack_names = rng.sample(["common", "hd", "bd"], rng.randint(1, 3))
        entry_version = installed
    packs = []
    for name in pack_names:
        entries = []
        if rng.random() < 0.8:
            entry = {"version": entry_version, "size": _rand_size(rng)}
            if rng.random() < 0.8:
                entry["ext"] = {"requiredDiskSpace": _rand_size(rng)}
            entries.append(entry)
        entries.append(
            {
                "version": "9.9.9",
                "size": rng.randint(1, 50) * GB,
                "ext": {"requiredDiskSpace": rng.randint(1, 50) * GB},
            }
        )
        packs.append((name, entries))
    return packs


def _kuro_plan(published: str, packs):
    packs_map = {name: entries for name, entries in packs}
    return dd.Plan(
        game_tag="wuwa",
        version=published,
        extra={kuropatch.EXTRA_KEY: {"packs": packs_map}},
    )


def _kuro_oracle(packs, installed: str) -> tuple[int, int]:
    """Sum of the installed version's own patch entries (per pack), from the spec."""
    base, *moved = str(installed).split("+")
    versions = {name: base for name, _ in packs}
    for item in moved:
        name, _, v = item.rpartition("-")
        if name in versions and v:
            versions[name] = v
    download = 0
    disk = 0
    for name, entries in packs:
        entry = next(
            (
                e
                for e in entries
                if isinstance(e, dict) and str(e.get("version") or "") == versions.get(name, "")
            ),
            None,
        )
        if entry is None:
            continue
        download += _number(entry.get("size"))
        ext = entry.get("ext")
        if isinstance(ext, dict):
            disk += _number(ext.get("requiredDiskSpace"))
    return download, disk


def _endfield_plan(published: str, pack_sizes):
    parts = tuple(
        dd.RemoteFile(
            path=f"pack{i}.zip",
            url=f"https://cdn.example/pack{i}.zip",
            size=s,
            md5="0" * 32,
        )
        for i, s in enumerate(pack_sizes)
    )
    total = sum(pack_sizes)
    source = dd.RemoteFile(
        path="Endfield.zip", url="https://cdn.example/Endfield.zip", size=total, md5="0" * 32
    )
    archive = dd.Archive(
        name="Endfield.zip", source=source, parts=parts, stream=True, slot="client"
    )
    return dd.Plan(
        game_tag="endfield",
        version=published,
        archives=(archive,),
        exe="Endfield.exe",
        extra={dd.FULL_UPDATE_KEY: True},
    )


def _sophon_plan(published: str, packages):
    # No publisher diffs (patch=None): the update takes the chunk path, so no update line (#1937).
    pkgs = tuple(SimpleNamespace(compressed_size=c, size=u, patch=None) for c, u in packages)
    return dd.Plan(game_tag="genshin", version=published, sophon=pkgs)


def _corrupt_cache(backend, variant: str, published: str, installed: str) -> None:
    latest = backend._latest_path()
    latest.parent.mkdir(parents=True, exist_ok=True)
    if variant == "no_version":
        latest.write_text(json.dumps({"checked_at": 0}))
    elif variant == "not_dict":
        latest.write_text(json.dumps([1, 2, 3]))
    elif variant == "bad_sizes":
        latest.write_text(
            json.dumps(
                {
                    "version": published,
                    "checked_at": 0,
                    "publisher_bytes": "5",
                    "disk_bytes": True,
                    "from_version": installed,
                }
            )
        )
    elif variant == "wrong_from":
        latest.write_text(
            json.dumps(
                {
                    "version": published,
                    "checked_at": 0,
                    "publisher_bytes": 5 * GB,
                    "disk_bytes": 20 * GB,
                    "from_version": "0.0.0",
                }
            )
        )
    elif variant == "zero_download":
        latest.write_text(
            json.dumps(
                {
                    "version": published,
                    "checked_at": 0,
                    "publisher_bytes": 0,
                    "disk_bytes": 10 * GB,
                    "from_version": installed,
                }
            )
        )
    elif variant == "negative":
        latest.write_text(
            json.dumps(
                {
                    "version": published,
                    "checked_at": 0,
                    "publisher_bytes": -5,
                    "disk_bytes": -1,
                    "from_version": installed,
                }
            )
        )
    elif variant == "no_installed":
        try:
            backend._version_path().unlink()
        except OSError:
            pass


def _run_world_inner(seed, rng, tmp_path, monkeypatch, counters, steps):
    root = tmp_path / f"world-{seed}"
    root.mkdir(parents=True)
    _set_xdg(monkeypatch, root)
    kind = rng.choice(["kuro", "endfield", "sophon", "plain"])
    counters[kind] = counters.get(kind, 0) + 1
    published = "2.0.0"
    plus_case = kind == "kuro" and rng.random() < 0.3
    installed = "1.0.0+hd-1.0.1" if plus_case else "1.0.0"
    steps.append(f"kind={kind} installed={installed} published={published}")

    backend = _make_backend(kind, root, "w")
    _install(backend, installed)
    steps.append("installed")

    if kind == "kuro":
        packs = _kuro_packs(rng, installed, plus_case)
        plan = _kuro_plan(published, packs)
        oracle_download, oracle_disk = _kuro_oracle(packs, installed)
        install_oracle = None
    elif kind == "endfield":
        pack_sizes = [rng.randint(1, 60) * GB for _ in range(rng.randint(1, 3))]
        plan = _endfield_plan(published, pack_sizes)
        oracle_download = sum(pack_sizes)
        oracle_disk = 0
        # The packs state no unpacked size, so their bytes are a floor and the backend's
        # measured hint wins when larger (#2374).
        hint = int(getattr(backend, "install_size_hint", 0) or 0)
        install_oracle = (oracle_download, max(oracle_download, hint))
    elif kind == "sophon":
        packages = [
            (rng.randint(1, 60) * GB, rng.randint(1, 60) * GB) for _ in range(rng.randint(1, 2))
        ]
        plan = _sophon_plan(published, packages)
        oracle_download = 0
        oracle_disk = 0
        comp = sum(c for c, _ in packages)
        uncomp = sum(u for _, u in packages)
        install_oracle = (comp, max(uncomp, comp))
    else:
        plan = dd.Plan(game_tag="plain", version=published)
        oracle_download = 0
        oracle_disk = 0
        install_oracle = None

    if plus_case:
        no_check = change_installed = corrupt = record_sync = shared = False
    else:
        no_check = rng.random() < 0.15
        change_installed = corrupt = record_sync = shared = False
        if not no_check:
            r = rng.random()
            if r < 0.25:
                change_installed = True
            elif r < 0.5:
                corrupt = True
            elif r < 0.7:
                record_sync = True
            elif r < 0.9:
                shared = True
    attempt_update = not shared and rng.random() < 0.5
    free_fits = rng.random() < 0.5

    counters["no_check"] = counters.get("no_check", 0) + (1 if no_check else 0)
    counters["changed"] = counters.get("changed", 0) + (1 if change_installed else 0)
    counters["corrupt"] = counters.get("corrupt", 0) + (1 if corrupt else 0)
    counters["record_sync"] = counters.get("record_sync", 0) + (1 if record_sync else 0)
    counters["shared"] = counters.get("shared", 0) + (1 if shared else 0)
    counters["plus"] = counters.get("plus", 0) + (1 if plus_case else 0)

    if not no_check:
        backend._load_manifest = lambda: plan
        backend.refresh_published_version()
        steps.append("check")
    else:
        steps.append("no-check")

    corrupt_variant = None
    if corrupt:
        corrupt_variant = rng.choice(
            [
                "no_version",
                "not_dict",
                "bad_sizes",
                "wrong_from",
                "zero_download",
                "negative",
                "no_installed",
            ]
        )
        _corrupt_cache(backend, corrupt_variant, published, installed)
        steps.append(f"corrupt={corrupt_variant}")

    if change_installed:
        _install(backend, "1.0.1")
        steps.append("change_installed")

    if record_sync:
        backend._record_synced_version(plan)
        steps.append("record_sync")

    if no_check or change_installed or record_sync or shared:
        expected_download = expected_disk = 0
    elif corrupt:
        if corrupt_variant == "bad_sizes":
            expected_download, expected_disk = 5, 1
        elif corrupt_variant == "zero_download":
            expected_download, expected_disk = 0, 10 * GB
        else:
            expected_download = expected_disk = 0
    else:
        expected_download, expected_disk = oracle_download, oracle_disk

    if not shared:
        status = backend.status()
        steps.append("status")
        if plus_case:
            assert backend.update_space_needed() == oracle_disk
        elif no_check:
            assert status.data.get("update_available") is False
            assert "latest_version" not in status.data
            assert "update_download_bytes" not in status.data
            assert "update_disk_bytes" not in status.data
        elif record_sync:
            assert status.data.get("update_available") is False
            assert "update_download_bytes" not in status.data
            assert "update_disk_bytes" not in status.data
        elif corrupt and corrupt_variant in ("no_version", "not_dict", "no_installed"):
            assert status.data.get("update_available") is False
            assert "update_download_bytes" not in status.data
        elif change_installed:
            assert status.data.get("update_available") is True
            assert "update_download_bytes" not in status.data
            assert "update_disk_bytes" not in status.data
        else:
            assert status.data.get("update_available") is True
            assert status.data.get("latest_version") == published
            if expected_download > 0:
                assert status.data.get("update_download_bytes") == expected_download
            else:
                assert "update_download_bytes" not in status.data
            if expected_disk > 0:
                assert status.data.get("update_disk_bytes") == expected_disk
            else:
                assert "update_disk_bytes" not in status.data

        if no_check:
            assert backend.published_install_sizes() is None
        elif corrupt and corrupt_variant != "no_installed":
            assert backend.published_install_sizes() is None
        elif install_oracle is not None:
            assert backend.published_install_sizes() == install_oracle
        else:
            assert backend.published_install_sizes() is None

    if shared:
        shared_backend = _make_backend(kind, root, "w2")
        _install(shared_backend, "1.0.1")
        steps.append("shared")
        s2 = shared_backend.status()
        assert "update_download_bytes" not in s2.data
        assert "update_disk_bytes" not in s2.data
        assert shared_backend.update_space_needed() == 0

    if attempt_update:
        counters["update_attempted"] = counters.get("update_attempted", 0) + 1
        if no_check:
            expected_need = 0
        elif corrupt:
            expected_need = {"bad_sizes": 1, "zero_download": 10 * GB}.get(corrupt_variant, 0)
        elif change_installed or record_sync:
            expected_need = 0
        else:
            expected_need = oracle_disk
        required = int(expected_need * 1.05)
        free = (required + 1) if free_fits else 0
        monkeypatch.setattr(diskspace, "free_bytes", lambda path: free)
        monkeypatch.setattr(winegame, "scan_pids", lambda *a, **k: [])
        monkeypatch.setattr(backend, "_before_sync", _before_sync_raises)
        steps.append("update")
        try:
            backend.update()
        except _BeforeSync:
            outcome = "allowed"
        except BackendError as e:
            outcome = "refused"
            assert "Not enough disk space" in e.message
        else:
            outcome = "completed"
        if expected_need > 0 and free < required:
            assert outcome == "refused", f"expected refusal, got {outcome}"
            counters["refused"] = counters.get("refused", 0) + 1
        else:
            assert outcome == "allowed", f"expected before_sync, got {outcome}"
            counters["allowed"] = counters.get("allowed", 0) + 1


def run_world(seed, tmp_path, monkeypatch, counters):
    rng = random.Random(seed)
    steps: list[str] = []
    try:
        _run_world_inner(seed, rng, tmp_path, monkeypatch, counters, steps)
    except AssertionError as e:
        raise AssertionError(f"seed={seed}\nsteps={' | '.join(steps)}\n{e}") from e
    except Exception as e:
        raise AssertionError(
            f"seed={seed}\nsteps={' | '.join(steps)}\n{type(e).__name__}: {e}"
        ) from e


def _print_counters(counters):
    print("\ncounters:", json.dumps(counters, sort_keys=True))


def test_sim_sizes_smoke(tmp_path, monkeypatch):
    counters: dict[str, int] = {}
    for seed in range(20):
        run_world(seed, tmp_path, monkeypatch, counters)
    _print_counters(counters)
    kinds = sum(counters.get(k, 0) for k in ("kuro", "endfield", "sophon", "plain"))
    assert kinds == 20


@pytest.mark.skipif(os.environ.get("NADARE_SIM") != "1", reason="long simulation run")
def test_sim_sizes_long(tmp_path, monkeypatch):
    n = SIM_SEEDS
    counters: dict[str, int] = {}
    for seed in range(n):
        run_world(seed, tmp_path, monkeypatch, counters)
    _print_counters(counters)
    kinds = sum(counters.get(k, 0) for k in ("kuro", "endfield", "sophon", "plain"))
    assert kinds == n
    assert counters.get("kuro", 0) >= n // 10
    assert counters.get("endfield", 0) >= n // 10
    assert counters.get("sophon", 0) >= n // 10
    assert counters.get("plain", 0) >= n // 10
    assert counters.get("no_check", 0) >= n // 20
    assert counters.get("changed", 0) >= n // 20
    assert counters.get("corrupt", 0) >= n // 20
    assert counters.get("record_sync", 0) >= n // 20
    assert counters.get("shared", 0) >= n // 20
    assert counters.get("plus", 0) >= n // 20
    assert counters.get("update_attempted", 0) >= n // 3
    assert counters.get("refused", 0) >= 10
    assert counters.get("allowed", 0) >= n // 20


def test_the_real_endfield_source_sets_the_flag():
    raw = (
        Path(__file__).resolve().parent.parent / "fixtures" / "catalog" / "endfield_get_latest.json"
    )
    plan = endfield.resolve(lambda url, headers=None: raw.read_bytes())
    assert plan.extra.get(dd.FULL_UPDATE_KEY) is True
