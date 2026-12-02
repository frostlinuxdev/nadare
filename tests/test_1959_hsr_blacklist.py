# SPDX-License-Identifier: GPL-3.0-or-later
"""#1959: HSR Update/Repair must not re-download quests the player deleted in the game.

The launcher's ``getGameConfigs`` reply names the game's own deleted-content list
(``StarRail_Data/Persistent/DownloadBlacklist.json``). The file is one JSON object per line
and each row names a game path in ``fileName``, as the game itself writes it; lines that do
not parse are skipped one by one. A recorded ``getGameConfigs`` reply is the fixture.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import replace
from pathlib import Path

import pytest

zstandard = pytest.importorskip("zstandard")

from _backend_helpers import make_context, write_exe  # noqa: E402
from test_sophon import Build  # noqa: E402

from nadare.backends import direct  # noqa: E402
from nadare.core import directdl as dd  # noqa: E402
from nadare.core import sophon  # noqa: E402
from nadare.core.sources import hoyo  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"
CONFIGS = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameConfigs?launcher_id=VYTpXlbWo8"
)
BRANCHES = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
    "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=4ziysqXOQ8"
)
BRANCHES_JSON = json.loads((FIXTURES / "hoyo_getGameBranches_hsr.json").read_text())
MAIN = BRANCHES_JSON["data"]["game_branches"][0]["main"]
BUILD = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
    f"?branch=main&package_id={MAIN['package_id']}&password={MAIN['password']}"
)

BLACKLIST = "StarRail_Data/Persistent/DownloadBlacklist.json"
#: Paths used for the line format itself; outside the two mirrored asset folders.
A = "StarRail_Data/Asb/Windows/quest.block"
B = "StarRail_Data/Asb/Windows/keep.bin"
#: The same quest under both names the game uses.
QUEST = "StarRail_Data/StreamingAssets/Asb/Windows/quest.block"
QUEST_P = "StarRail_Data/Persistent/Asb/Windows/quest.block"
KEEP = "StarRail_Data/StreamingAssets/Asb/Windows/keep.bin"
KEEP_P = "StarRail_Data/Persistent/Asb/Windows/keep.bin"
FOLDER = "StarRail_Data/StreamingAssets/Asb/Windows"


class FakeFetch:
    """Serves ``routes`` (exact URL -> bytes) and records every call."""

    def __init__(self, routes: dict[str, bytes]):
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, url, headers=None):
        self.calls.append(url)
        if url not in self.routes:
            raise AssertionError(f"unexpected fetch: {url}")
        return self.routes[url]


def _configs(blacklist: object = BLACKLIST) -> bytes:
    """The recorded HSR launch config with its ``blacklist_dir`` replaced."""
    doc = json.loads((FIXTURES / "hoyo_getGameConfigs_hsr.json").read_text())
    for config in doc["data"]["launch_configs"]:
        config["blacklist_dir"] = blacklist
    return json.dumps(doc).encode()


def _line(file_name: object, **fields: object) -> str:
    """One row of the game's list: a JSON object with ``fileName`` and whatever else."""
    return json.dumps({"fileName": file_name, **fields})


def _lines(*rows: str) -> str:
    return "\n".join(rows) + "\n"


def _write_blacklist(install: Path, body: bytes | str) -> Path:
    path = install / BLACKLIST
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body.encode() if isinstance(body, str) else body)
    return path


def _routes(configs: bytes | None = None) -> dict[str, bytes]:
    return {
        BRANCHES: (FIXTURES / "hoyo_getGameBranches_hsr.json").read_bytes(),
        BUILD: (FIXTURES / "hoyo_getBuild_hsr.json").read_bytes(),
        CONFIGS: configs if configs is not None else _configs(),
    }


def _backend(tmp_path: Path) -> direct.StarRailBackend:
    return direct.StarRailBackend(
        make_context(
            tmp_path,
            "direct-hsr",
            {"prefix": str(tmp_path / "pfx"), "install_dir": str(tmp_path / "hsr")},
        )
    )


def _read(install: Path) -> frozenset[str] | None:
    return hoyo.read_blacklist(install, BLACKLIST)


# --------------------------------------------------- the launcher's blacklist path
def test_the_blacklist_path_is_the_one_the_launcher_names():
    fetch = FakeFetch({CONFIGS: (FIXTURES / "hoyo_getGameConfigs_hsr.json").read_bytes()})

    assert hoyo.blacklist_path("hkrpg_global", fetch) == BLACKLIST
    assert fetch.calls == [CONFIGS]


@pytest.mark.parametrize(
    "value",
    [
        r"..\Secrets\list.json",
        "../outside/list.json",
        "StarRail_Data/../../list.json",
        r"StarRail_Data\..\DownloadBlacklist.json",
        "/etc/nadare/list.json",
        r"C:\Users\player\list.json",
        "",
        None,
        4,
    ],
)
def test_a_blacklist_path_outside_the_game_folder_is_ignored(value):
    assert hoyo.blacklist_path("hkrpg_global", FakeFetch({CONFIGS: _configs(value)})) is None


def test_a_game_the_launcher_gives_no_blacklist_keeps_none():
    doc = {
        "retcode": 0,
        "message": "OK",
        "data": {
            "launch_configs": [
                {"game": {"id": "gopR6Cufr3", "biz": "hk4e_global"}, "blacklist_dir": ""}
            ]
        },
    }
    fetch = FakeFetch({CONFIGS: json.dumps(doc).encode()})

    assert hoyo.blacklist_path("hk4e_global", fetch) is None


# ------------------------------------------------------- reading the game's own list
def test_read_blacklist_reads_one_json_object_per_line(tmp_path):
    _write_blacklist(
        tmp_path,
        _lines(
            _line(r"StarRail_Data\Asb\Windows\quest.block", id=1),
            _line("StarRail_Data/Asb/Windows/keep.bin", size=4),
        ),
    )

    assert _read(tmp_path) == frozenset({A, B})


def test_read_blacklist_skips_bad_lines_and_keeps_the_good_ones(tmp_path, caplog):
    _write_blacklist(
        tmp_path,
        _lines(
            "not json",
            _line(A),
            '{"other": "row"}',
            _line(5),
            "[]",
            '"text"',
            "{}",
            _line(B),
        ),
    )
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="nadare.core.sources.hoyo"):
        assert _read(tmp_path) == frozenset({A, B})

    assert caplog.records == []  # one bad line never costs the file


@pytest.mark.parametrize(
    "given",
    [
        r"StarRail_Data\StreamingAssets\Asb\Windows\quest.block",
        QUEST_P,
    ],
)
def test_read_blacklist_names_both_mirrored_asset_folders(tmp_path, given):
    _write_blacklist(tmp_path, _lines(_line(given)))

    assert _read(tmp_path) == frozenset({QUEST, QUEST_P})


def test_read_blacklist_drops_paths_that_leave_the_game_folder(tmp_path):
    _write_blacklist(
        tmp_path,
        _lines(
            _line("../evil.bin"),
            _line("StarRail_Data/../evil.bin"),
            _line("/etc/passwd"),
            _line(r"C:\Windows\system32\evil.dll"),
            _line(".nadare/sophon-hsr-4.7.0.done"),
            _line(A),
        ),
    )

    assert _read(tmp_path) == frozenset({A})


def test_a_file_with_no_usable_line_means_no_exclusions(tmp_path, caplog):
    _write_blacklist(
        tmp_path,
        _lines("not json", "[]", '{"paths": ["StarRail_Data/Asb/Windows/quest.block"]}'),
    )
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="nadare.core.sources.hoyo"):
        assert _read(tmp_path) == frozenset()

    assert len(caplog.records) == 1  # one line, never a failed update


@pytest.mark.parametrize("body", [b"", b"\n", b"\n  \n\t\n"])
def test_a_blank_blacklist_means_no_exclusions(tmp_path, body, caplog):
    _write_blacklist(tmp_path, body)
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="nadare.core.sources.hoyo"):
        assert _read(tmp_path) == frozenset()

    assert caplog.records == []


def test_a_missing_blacklist_file_means_no_exclusions(tmp_path, caplog):
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="nadare.core.sources.hoyo"):
        assert _read(tmp_path) is None

    assert caplog.records == []  # a player who deleted nothing has no file


def test_a_symlinked_blacklist_is_ignored(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(_lines(_line(A)), encoding="utf-8")
    path = tmp_path / BLACKLIST
    path.parent.mkdir(parents=True)
    os.symlink(outside, path)

    assert _read(tmp_path) is None


def test_an_oversized_blacklist_is_ignored(tmp_path, caplog):
    _write_blacklist(tmp_path, b"x" * ((4 << 20) + 1))
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="nadare.core.sources.hoyo"):
        assert _read(tmp_path) is None

    assert caplog.records == []


# ---------------------------------------------------- getGameConfigs failing is old news
def test_a_failed_get_game_configs_means_no_exclusions(tmp_path):
    _write_blacklist(tmp_path, _lines(_line(A)))
    fetch = FakeFetch({CONFIGS: b'{"retcode":-1,"message":"boom"}'})

    assert hoyo.excluded_paths("hkrpg_global", tmp_path, fetch) == frozenset()


def test_excluded_paths_reads_the_file_the_launcher_names(tmp_path):
    _write_blacklist(tmp_path, _lines(_line(QUEST), _line(KEEP)))
    fetch = FakeFetch({CONFIGS: _configs()})

    assert hoyo.excluded_paths("hkrpg_global", tmp_path, fetch) == frozenset(
        {QUEST, QUEST_P, KEEP, KEEP_P}
    )


# --------------------------------------------------------------- the Sophon sync plan
def _sync(tmp_path, build: Build, excluded=(), name="hsr-4.7.0", root_name="hsr"):
    server = build.serve()
    try:
        package = build.package(name)
        if excluded:
            package = replace(package, exclude=frozenset(excluded))
        root = tmp_path / root_name
        sophon.sync_package(package, root, workers=1)
        return root, build
    finally:
        server.close()


def md5_chunk(data: bytes) -> str:
    digest = hashlib.md5(data).hexdigest()
    return f"{digest[:16]}_{digest}"


def test_a_blacklisted_file_is_not_fetched(tmp_path):
    build = Build({QUEST: b"quest-data", KEEP: b"keep-data"})

    root, _ = _sync(tmp_path, build, excluded=[QUEST])

    assert (root / KEEP).read_bytes() == b"keep-data"
    assert not (root / QUEST).exists()
    requested = [request for request in build.chunk_requests() if "/chunks/" in request]
    assert requested == [f"/chunks/{md5_chunk(b'keep-data')}"]
    ledger = (root / dd.STATE_DIR / "sophon-hsr-4.7.0.files").read_text(encoding="utf-8")
    assert QUEST not in ledger.splitlines()


def test_an_entry_containing_a_blacklisted_folder_is_not_fetched(tmp_path):
    audio = "StarRail_Data/Audio/keep.bin"
    build = Build({QUEST: b"quest-data", audio: b"audio-data"})

    root, _ = _sync(tmp_path, build, excluded=[FOLDER])

    assert not (root / QUEST).exists()
    assert (root / audio).read_bytes() == b"audio-data"


def test_matching_ignores_case(tmp_path):
    build = Build({QUEST: b"quest-data", "StarRail_Data/Audio/keep.bin": b"audio-data"})

    root, _ = _sync(tmp_path, build, excluded=[FOLDER.upper()])

    assert not (root / QUEST).exists()
    assert (root / "StarRail_Data/Audio/keep.bin").exists()


def test_one_line_naming_the_other_folder_excludes_the_asset(tmp_path):
    _write_blacklist(tmp_path, _lines(_line(QUEST_P)))
    build = Build({QUEST: b"quest-data", "StarRail_Data/Audio/keep.bin": b"audio-data"})

    root, _ = _sync(tmp_path, build, excluded=hoyo.read_blacklist(tmp_path, BLACKLIST))

    assert not (root / QUEST).exists()
    assert (root / "StarRail_Data/Audio/keep.bin").exists()


def test_an_excluded_file_already_on_disk_is_left_alone(tmp_path):
    build = Build({QUEST: b"quest-data", KEEP: b"keep-data"})
    root, _ = _sync(tmp_path, build, root_name="hsr")
    # The player's copy is older than the ledger: the prune would remove it without the fix.
    old = 1_000_000_000
    os.utime(root / QUEST, (old, old))

    _sync(tmp_path, build, excluded=[QUEST], root_name="hsr")

    assert (root / QUEST).read_bytes() == b"quest-data"
    ledger = (root / dd.STATE_DIR / "sophon-hsr-4.7.0.files").read_text(encoding="utf-8")
    assert QUEST not in ledger.splitlines()
    assert KEEP in ledger.splitlines()


def test_a_file_under_an_excluded_folder_is_left_alone(tmp_path):
    build = Build({QUEST: b"quest-data", KEEP: b"keep-data"})
    root, _ = _sync(tmp_path, build, root_name="hsr")
    old = 1_000_000_000
    os.utime(root / QUEST, (old, old))

    _sync(tmp_path, build, excluded=[FOLDER], root_name="hsr")

    # A folder in the list excludes both files from the fetch, and the prune keeps both.
    assert (root / QUEST).read_bytes() == b"quest-data"
    assert (root / KEEP).read_bytes() == b"keep-data"
    ledger = (root / dd.STATE_DIR / "sophon-hsr-4.7.0.files").read_text(encoding="utf-8")
    assert QUEST not in ledger.splitlines()
    assert KEEP not in ledger.splitlines()


# ------------------------------------------------------- the HSR backend wires it in
def test_the_hsr_plan_carries_the_deleted_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(hoyo, "default_fetch", FakeFetch(_routes()))
    backend = _backend(tmp_path)
    _write_blacklist(backend.install_dir(), _lines(_line(QUEST)))

    plan = backend.plan()

    assert plan.sophon
    assert all(package.exclude == frozenset({QUEST, QUEST_P}) for package in plan.sophon)


def test_update_hands_the_deleted_paths_to_the_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(hoyo, "default_fetch", FakeFetch(_routes()))
    backend = _backend(tmp_path)
    _write_blacklist(backend.install_dir(), _lines(_line(QUEST)))
    write_exe(backend.direct_target(), "MZ")
    synced = []
    monkeypatch.setattr(
        sophon, "sync_package", lambda package, root, **kwargs: synced.append(package)
    )

    backend.update()

    assert synced
    assert all(QUEST in package.exclude for package in synced)


def test_a_broken_get_game_configs_leaves_the_plan_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(
        hoyo, "default_fetch", FakeFetch(_routes(b'{"retcode":-1,"message":"boom"}'))
    )
    backend = _backend(tmp_path)
    _write_blacklist(backend.install_dir(), _lines(_line(QUEST)))

    plan = backend.plan()

    assert plan.version == "4.6.0"
    assert all(package.exclude == frozenset() for package in plan.sophon)


def test_check_does_not_report_the_deleted_file_as_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(hoyo, "default_fetch", FakeFetch(_routes()))
    backend = _backend(tmp_path)
    _write_blacklist(backend.install_dir(), _lines(_line(QUEST)))
    write_exe(backend.direct_target(), "MZ")
    (backend.prefix() / "drive_c").mkdir(parents=True)
    state = backend.install_dir() / dd.STATE_DIR
    state.mkdir(parents=True)
    plan = backend.plan()
    for package in plan.sophon:
        (state / f"sophon-{package.name}.done").write_text(package.manifest_id, encoding="utf-8")

    result = backend.verify(quick=True)

    # Check reads the same plan as Update: the deleted path is excluded from every package,
    # and its absence from disk is not reported.
    assert all(package.exclude == frozenset({QUEST, QUEST_P}) for package in plan.sophon)
    assert result["verified"], result["message"]
    assert not (backend.install_dir() / QUEST).exists()


@pytest.mark.parametrize(
    ("path", "excluded"),
    [
        ("StarRail_Data/Persistent/Video/quest_1.usm", True),  # the file itself
        ("starrail_data/persistent/video/QUEST_1.USM", True),  # case
        ("StarRail_Data/Persistent/Video/quest_10.usm", False),  # longer name, same start
        ("StarRail_Data/Persistent/Video/old_quest_1.usm", False),  # longer name, same end
        ("StarRail_Data/Persistent/Story/ch2/a.block", True),  # below a listed folder
        ("StarRail_Data/Persistent/Story/ch20/a.block", False),  # a sibling folder
        ("Games/StarRail_Data/Persistent/Story/ch2/a.block", True),  # with a prefix
    ],
)
def test_a_deleted_path_matches_whole_path_parts_only(path, excluded):
    deleted = ("StarRail_Data/Persistent/Video/quest_1.usm", "StarRail_Data/Persistent/Story/ch2")
    lowered = frozenset(p.lower() for p in deleted)
    assert sophon._excluded_path(path, lowered) is excluded
