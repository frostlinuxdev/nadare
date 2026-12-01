# SPDX-License-Identifier: GPL-3.0-or-later
"""Seeded world simulation of range-piece cleanup (GitHub PR #5).

A *world* is one game folder and a few real :func:`download.download` calls into it against
the in-process test server (``tests/_httpserver.py``), with the range threshold lowered so
small bodies download in ranges. Games and folder shapes come from each game's live plan
(resolved read-only on 2026-11-30): the folder that holds the most loose files, scaled down.

Each download is one scenario: plain, Stop part-way then resume (same or another worker
count, or no resume), a server that ignores ranges, a body that fails its hash, a verified
``.part`` already there, the state a killed process leaves (record and some pieces), and
pieces with no record (cannot happen in Nadare, checked anyway).

Oracle, written from the rules and not from the code:
- a finished download has the right bytes and leaves no ``.part``, piece or record (pieces
  planted with no record may stay: Nadare never makes them, the #1833 sweep removes them);
- nothing that is not this target's ``.part``/piece/record changes (other files, look-alikes);
- no download lists its folder (the bug: a listing per finished file);
- after a Stop, a piece never exists without its record;
- after a failed hash, no piece and no record are left;
- a download never ends with wrong bytes in place, whatever was on disk before;
- with an honest server and the right hash, leftovers never cost a second full download.

``NADARE_SIM=1`` runs ``SIM_SEEDS`` worlds (1,000 by default); 20 always run.
``SIM_SEED=N`` with ``-k single_seed`` replays one world.
"""

from __future__ import annotations

import hashlib
import os
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from _httpserver import Server

from nadare.core import download as dl
from nadare.core.events import Cancel, Cancelled

SEEDS = int(os.environ.get("SIM_SEEDS", "1000"))
THRESHOLD = 4096

#: game -> (the folder with the most loose files, its real file count), live plans 2026-11-30.
#: Archive and Sophon games download a few big files into the download cache instead.
GAMES: dict[str, tuple[str, int]] = {
    "pgr": ("PGR_Data/StreamingAssets/resource/matrix", 84874),
    "azurpromilia-jp": ("AzurPromiliaJP_Data/StreamingAssets/.res/raw_streaming_package", 26868),
    "hbr": ("HeavenBurnsRed_Data/StreamingAssets/aa/StandaloneWindows64", 15479),
    "gfl2": ("GF2_Exilium_Data/LocalCache/Data/AssetBundles_Windows", 14389),
    "stellasora": ("StellaSora_Data/StreamingAssets/InstallResource", 9103),
    "bpsr": ("BPSR_Data/StreamingAssets/container/Patch", 8934),
    "snowbreak": ("Game/Content/Paks", 633),
    "arknights": ("Arknights_Data/StreamingAssets/AB/Windows/battle/prefabs/effects", 555),
    "wuwa": ("Client/Binaries/Win64/ThirdParty/KrPcSdk_Global/KRSDKRes/skin/res_common", 93),
    "tof": ("Client/WindowsNoEditor/Hotta/Content/Paks", 46),
    "nte": ("Client/WindowsNoEditor/HT/Content/Paks", 9),
    "archive-cache": (".nadare-dl", 3),
}
#: Files a world puts in the folder at most (the listing check does not need 85k).
MAX_FOLDER = 300

SCENARIOS = ("plain", "stop_resume", "no_ranges", "bad_hash", "verified_part", "killed", "orphans")
SCENARIO_WEIGHTS = (3, 4, 1, 2, 1, 3, 1)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ours(dest: Path, path: Path) -> bool:
    """Whether ``path`` is ``dest``'s download state (its .part, a piece, the record)."""
    part = dest.name + ".part"
    name = path.name
    if path.parent != dest.parent:
        return False
    if name in (part, part + ".ranges.json", dest.name + ".nadare-new"):
        return True
    rest = name.removeprefix(part + "-").removesuffix(".done")
    return name.startswith(part + "-") and rest.isdecimal()


def _pieces(dest: Path) -> list[Path]:
    return [
        p
        for p in dest.parent.iterdir()
        if _ours(dest, p) and not p.name.endswith(".json") and p.name != dest.name + ".part"
    ]


def _record(dest: Path) -> Path:
    return dest.with_name(dest.name + ".part.ranges.json")


@dataclass
class Tally:
    counts: Counter = field(default_factory=Counter)

    def add(self, key: str, n: int = 1) -> None:
        self.counts[key] += n


class Listings:
    """Counts listings of one folder (Path.iterdir, os.scandir, os.listdir)."""

    def __init__(self, monkeypatch):
        self.folder: Path | None = None
        self.count = 0
        self.refetches = 0  # "integrity check failed ...; retrying from scratch"
        real_iterdir, real_scandir, real_listdir = Path.iterdir, os.scandir, os.listdir
        outer = self

        def iterdir(p):
            outer._seen(p)
            return real_iterdir(p)

        def scandir(p="."):
            outer._seen(p)
            return real_scandir(p)

        def listdir(p="."):
            outer._seen(p)
            return real_listdir(p)

        monkeypatch.setattr(Path, "iterdir", iterdir)
        monkeypatch.setattr(dl.os, "scandir", scandir)
        monkeypatch.setattr(dl.os, "listdir", listdir)

    def _seen(self, p) -> None:
        if self.folder is not None and Path(p) == self.folder:
            self.count += 1


def _fill_folder(rng: random.Random, folder: Path, real_count: int) -> dict[Path, bytes]:
    folder.mkdir(parents=True, exist_ok=True)
    files: dict[Path, bytes] = {}
    n = min(real_count, MAX_FOLDER)
    for i in range(rng.randint(max(1, n // 2), n)):
        files[folder / f"asset{i:05d}.ab"] = f"game file {i}".encode()
    # Look-alikes a game may ship: never ours, must survive every clear.
    for name in (
        "movie.part-0",
        "level.part-2.done",
        "save.part.ranges.json",
        "x.part-a",
        "asset00000.ab.part-x",
        "asset00000.ab.part-40.bak",
        "asset00000.abc.part-1",
    ):
        if rng.random() < 0.6:
            files[folder / name] = b"look-alike " + name.encode()
    for path, data in files.items():
        path.write_bytes(data)
    return files


def _plant_killed(rng: random.Random, dest: Path, body: bytes, workers: int) -> None:
    """What a killed ranged download leaves: its record and some pieces, maybe .done ones."""
    _record(dest).write_text(rng.choice(["0" * 64, _sha(b"another identity")]))
    for i in range(workers):
        roll = rng.random()
        piece = dest.with_name(f"{dest.name}.part-{i}")
        if roll < 0.3:
            piece.write_bytes(body[: rng.randint(0, len(body) // workers)])
        elif roll < 0.45:
            piece.with_name(piece.name + ".done").write_bytes(rng.randbytes(rng.randint(1, 64)))


def _plant_orphans(rng: random.Random, dest: Path) -> None:
    for i in rng.sample(range(32), rng.randint(1, 4)):
        dest.with_name(f"{dest.name}.part-{i}").write_bytes(rng.randbytes(rng.randint(1, 512)))


def _download(
    server: Server,
    dest: Path,
    body: bytes,
    *,
    sha: str,
    workers: int,
    resume: bool = True,
    stop_after: int | None = None,
    listings: Listings,
) -> str:
    """Run one download; return ``ok``, ``stopped`` or ``failed``."""
    cancel = Cancel()
    seen = [0]

    def emit(event) -> None:
        seen[0] += 1
        if "retrying from scratch" in str(getattr(event, "message", "")):
            listings.refetches += 1
        if stop_after is not None and seen[0] >= stop_after:
            cancel.cancel()

    listings.folder = dest.parent
    try:
        dl.download(
            server.url + "/" + dest.name,
            dest,
            expected_sha256=sha,
            expected_size=len(body),
            retries=0,
            backoff=0,
            chunk=512,
            resume=resume,
            emit=emit,
            cancel=cancel,
            range_workers=workers,
        )
    except Cancelled:
        return "stopped"
    except dl.DownloadError:
        return "failed"
    finally:
        listings.folder = None
    return "ok"


def run_world(seed: int, root: Path, server: Server, listings: Listings, tally: Tally) -> None:
    rng = random.Random(seed)
    game = rng.choice(sorted(GAMES))
    rel, real_count = GAMES[game]
    folder = root / f"w{seed}" / rel
    others = _fill_folder(rng, folder, real_count)
    tally.add(f"game:{game}")
    steps: list[str] = [f"seed={seed} game={game} files={len(others)}"]

    def check(cond: bool, what: str) -> None:
        if not cond:
            raise AssertionError(f"{what}\n  " + "\n  ".join(steps))

    for n in range(rng.randint(1, 4)):
        dest = folder / f"target{n}.pak"
        size = rng.choice([rng.randint(1, THRESHOLD), rng.randint(THRESHOLD + 1, 60_000)])
        body = rng.randbytes(size)
        server.objects["/" + dest.name] = body
        server.ignore_range = False
        workers = rng.randint(1, 32)
        scenario = rng.choices(SCENARIOS, SCENARIO_WEIGHTS)[0]
        steps.append(f"{dest.name} size={size} workers={workers} {scenario}")
        tally.add(f"scenario:{scenario}")
        tally.add("ranged" if size > THRESHOLD else "single")
        before = listings.count
        refetches_before = listings.refetches
        sha = _sha(body)

        if scenario == "verified_part":
            dest.with_name(dest.name + ".part").write_bytes(body)
            _plant_killed(rng, dest, body, rng.randint(2, 32))
        elif scenario == "killed":
            _plant_killed(rng, dest, body, rng.randint(2, 32))
        elif scenario == "orphans":
            _plant_orphans(rng, dest)
        elif scenario == "no_ranges":
            server.ignore_range = True
        elif scenario == "bad_hash":
            sha = _sha(body + b"!")
            if rng.random() < 0.4:
                _plant_orphans(rng, dest)  # a failed hash clears them too (forced clear)
                tally.add("bad_hash_with_orphans")

        if scenario == "stop_resume":
            outcome = _download(
                server,
                dest,
                body,
                sha=sha,
                workers=workers,
                stop_after=rng.randint(1, 12),
                listings=listings,
            )
            steps.append(f"  first run: {outcome}")
            if outcome == "stopped":
                tally.add("stopped")
                pieces = _pieces(dest)
                check(
                    not pieces or _record(dest).exists(),
                    f"pieces without their record after a Stop: {[p.name for p in pieces]}",
                )
                workers = rng.choice([workers, rng.randint(1, 32)])
                resume = rng.random() < 0.8
                tally.add("resume" if resume else "restart")
                steps.append(f"  again: workers={workers} resume={resume}")
                outcome = _download(
                    server, dest, body, sha=sha, workers=workers, resume=resume, listings=listings
                )
        else:
            outcome = _download(server, dest, body, sha=sha, workers=workers, listings=listings)
        steps.append(f"  -> {outcome}")
        tally.add(f"outcome:{outcome}")

        if scenario == "bad_hash":
            check(outcome == "failed", f"a body that fails its hash gave {outcome}")
            check(
                not _pieces(dest) and not _record(dest).exists(),
                f"pieces left after a failed hash: {[p.name for p in _pieces(dest)]}",
            )
            check(not dest.exists(), "a body that failed its hash was put in place")
        else:
            check(outcome == "ok", f"expected the download to finish, got {outcome}")
            check(dest.read_bytes() == body, "wrong bytes in place")
            # The server is honest and the hash right: stale state must be cleared before the
            # transfer, not found by the final hash check and repaired by a second download.
            check(
                listings.refetches == refetches_before,
                "the download failed its hash on leftovers and fetched everything again",
            )
            left = [p.name for p in folder.iterdir() if _ours(dest, p)]
            if scenario == "orphans" and left:
                # Accepted (PR #5): pieces with no record are not Nadare's state (the record
                # is written before them); a download no longer finds them by listing the
                # folder. The sweep after a successful sync removes them (#1833).
                check(
                    all(_ours(dest, dest.parent / n) and not n.endswith(".json") for n in left),
                    f"more than orphan pieces left: {sorted(left)}",
                )
                tally.add("orphans_left_for_the_sweep")
            else:
                check(left == [], f"download state left after success: {sorted(left)}")
            if scenario in ("killed", "verified_part"):
                tally.add(f"cleared:{scenario}")
        check(
            listings.count == before,
            f"the folder was listed {listings.count - before} times during one download",
        )

        for path, data in others.items():
            check(path.exists() and path.read_bytes() == data, f"{path.name} changed or vanished")
        if outcome == "ok":
            others[dest] = body


@pytest.fixture
def world_env(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", THRESHOLD)
    monkeypatch.setattr(dl, "wait", lambda *a, **k: None)
    server = Server({}, keepalive=True)
    listings = Listings(monkeypatch)
    try:
        yield tmp_path, server, listings
    finally:
        server.close()


def _run(seeds, world_env) -> Tally:
    root, server, listings = world_env
    tally = Tally()
    for seed in seeds:
        run_world(seed, root, server, listings, tally)
    return tally


def test_smoke_20_worlds_always_run(world_env):
    tally = _run(range(20), world_env)
    assert sum(v for k, v in tally.counts.items() if k.startswith("game:")) == 20


@pytest.mark.skipif(os.environ.get("NADARE_SIM") != "1", reason="set NADARE_SIM=1")
def test_the_thousand_world_run(world_env, capsys):
    tally = _run(range(SEEDS), world_env)
    with capsys.disabled():
        print("\nrange-cleanup sim:", dict(sorted(tally.counts.items())))
    c = tally.counts
    assert all(c[f"game:{g}"] >= SEEDS // 40 for g in GAMES), c
    assert all(c[f"scenario:{s}"] >= SEEDS // 20 for s in SCENARIOS), c
    assert c["ranged"] >= SEEDS // 2 and c["single"] >= SEEDS // 4, c
    assert c["stopped"] >= SEEDS // 20, c
    assert c["resume"] >= 10 and c["restart"] >= 5, c
    assert c["cleared:killed"] >= SEEDS // 20, c
    assert c["bad_hash_with_orphans"] >= SEEDS // 20, c


@pytest.mark.skipif(os.environ.get("NADARE_SIM") != "1", reason="set NADARE_SIM=1")
def test_single_seed_replay(world_env):
    _run([int(os.environ.get("SIM_SEED", "0"))], world_env)
