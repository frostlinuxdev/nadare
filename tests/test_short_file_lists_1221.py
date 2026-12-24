# SPDX-License-Identifier: GPL-3.0-or-later
"""An empty, cut-off or wrong file list never removes or downgrades an installed game."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from nadare.backends.czn import update as czn_update
from nadare.backends.czn.backend_parts.runner import RunnerMixin
from nadare.backends.direct_games import DnaBackend
from nadare.core import directdl, externalops, externalpatch, gameversion, maintenance, runners
from nadare.core.backends import BackendError
from nadare.core.sources import dna, gfl2, hoyo, kuro, nte, r1999, silverpalace, wuwa

CDN = "https://cdn.invalid"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _put(root, path, data=b"x"):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(data)
    return file


def _json(value) -> bytes:
    return json.dumps(value).encode()


# ---- the shared downloader --------------------------------------------------
def _plan(version, *names, prune=True, archives=()):
    return directdl.Plan(
        "demo",
        version,
        files=tuple(
            directdl.RemoteFile(n, f"{CDN}/{n}", size=1, md5=_md5(b"x")) for n in names
        ),
        archives=tuple(archives),
        exe="Bin/Game.exe",
        prune_files=prune,
    )


def test_a_list_without_the_installed_game_program_is_refused(tmp_path):
    exe, data = _put(tmp_path, "Bin/Game.exe"), _put(tmp_path, "data.pak")
    directdl.sync(_plan("1", "Bin/Game.exe", "data.pak"), tmp_path)

    with pytest.raises(directdl.DirectError, match="Game.exe"):
        directdl.sync(_plan("2", "data.pak"), tmp_path)

    assert exe.exists() and data.exists()


def test_the_game_program_may_change_its_case_in_the_list(tmp_path):
    _put(tmp_path, "Bin/Game.exe")
    _put(tmp_path, "gone.pak")
    directdl.sync(_plan("1", "Bin/Game.exe", "gone.pak"), tmp_path)
    _put(tmp_path, "bin/game.exe")

    directdl.sync(_plan("2", "bin/game.exe"), tmp_path)

    assert not (tmp_path / "gone.pak").exists()


# ---- the publishers' lists --------------------------------------------------
@pytest.mark.parametrize("xml", ["<ResList/>", "<ResList><New/></ResList>"])
def test_nte_refuses_a_list_without_the_game(xml):
    with pytest.raises(directdl.DirectError, match="does not install"):
        nte.require_game(nte.plan_from_xml(xml, CDN, "1.1"))


def _gfl2_fetch(listing: bytes):
    plug = {
        "ab_resource_version": "1.0.1",
        "game_client_version": "1.0",
        "ab_resource_addr": CDN,
        "game_download_addr": CDN,
    }

    def fetch(url, _headers):
        if url.endswith("Version.txt"):
            return listing
        return _json({"data": {"flexible_config": {"nexon_plug": plug}}})

    return fetch


GFL2_ROW = f"{{0}}/data.bundle#{_md5(b'x')}#1#1"


@pytest.mark.parametrize(
    "listing",
    ["", "\n\n", "<html>Maintenance</html>", GFL2_ROW + "\n{0}/cut-off-na"],
)
def test_gfl2_refuses_a_list_that_is_not_one(listing):
    with pytest.raises(directdl.DirectError, match=r"Version\.txt"):
        gfl2.resolve(_gfl2_fetch(listing.encode()))


def test_gfl2_client_only_needs_no_list():
    assert not gfl2.resolve(_gfl2_fetch(b""), client_only=True).files


def test_silver_palace_refuses_a_list_without_its_program():
    payload = {
        "schema": 1,
        "game_tag": silverpalace.GAME_TAG,
        "version": "1.1",
        "base_urls": ["https://cdn.elementagames.com/"],
        "files": [{"path": "other.dat", "size": 1, "md5": _md5(b"x"), "url": "other.dat"}],
    }
    with pytest.raises(silverpalace.ManifestError, match="SilverPalace"):
        silverpalace.require_game(silverpalace._parse(payload))


def test_wuwa_refuses_an_empty_pack():
    packs = {k: {"indexFile": k, "baseUrl": "data/", "version": "3.8.1"} for k in ("common", "hd")}
    index = {
        "cdnList": [{"P": 1, "url": CDN + "/"}],
        "resourcePacks": packs,
        "bundles": {"hd": {"resourcePacks": list(packs)}},
    }

    def fetch(url, _headers):
        if url == wuwa.BUNDLE_INDEX_URL:
            return _json(index)
        rows = [{"dest": wuwa.EXE, "md5": _md5(b"x"), "size": 1}]
        return _json({"resource": [] if url.endswith("hd") else rows})

    with pytest.raises(directdl.DirectError, match="'hd'"):
        kuro.resolve_bundle(
            wuwa.BUNDLE_INDEX_URL, game_tag="wuwa", exe=wuwa.EXE, tier="hd", fetch=fetch
        )


def test_r1999_refuses_no_package_when_the_whole_game_was_asked_for():
    def post(url, _body, _headers):
        data = {"latestVersion": "3.9.1"} if url.endswith("/version") else None
        return _json({"code": 200, "data": data})

    with pytest.raises(directdl.DirectError, match="package"):
        r1999.resolve(post)
    assert not r1999.resolve(post, current_version="3.9.0").archives


# ---- Chaos Zero Nightmare ---------------------------------------------------
def _czn_row(name: str) -> str:
    return f"0|F|/{name}|10|chunk|0|1|0|{_md5(b'x')}|{_md5(b'z')}"


@pytest.fixture
def czn(tmp_path, monkeypatch):
    rows = [_czn_row("a.exe"), _czn_row("b.dat")]
    _put(tmp_path, "a.exe")
    _put(tmp_path, "b.dat")
    upf = _put(tmp_path, "marker.upf", _json({"local_version": 10}))
    cache = _put(tmp_path, "cache.json", _json({"version_no": 10, "files": rows}))
    monkeypatch.setattr(czn_update, "GAME_DIR", tmp_path)
    monkeypatch.setattr(czn_update, "UPF", upf)
    monkeypatch.setattr(czn_update, "STAT_CACHE", tmp_path / "stat.json")
    monkeypatch.setattr(czn_update, "MANIFEST_CACHE", cache)
    monkeypatch.setattr(czn_update, "game_running", lambda: False)
    monkeypatch.setattr(czn_update, "resolve_latest", lambda _n: (11, "probe"))

    def run(manifest):
        monkeypatch.setattr(czn_update, "fetch_manifest", lambda _n: manifest)
        code = czn_update.main(["update", "--apply"])
        local = json.loads(upf.read_text())["local_version"]
        return code, local, json.loads(cache.read_text())["version_no"]

    return SimpleNamespace(root=tmp_path, rows=rows, upf=upf, run=run)


@pytest.mark.parametrize("short", ["0|F|/b.dat|10", "0|F", "0"])
def test_czn_refuses_a_cut_off_row(czn, short):
    code, local, cached = czn.run({"version_no": 11, "files": [czn.rows[0], short]})
    assert (code, local, cached) == (2, 10, 10)
    assert (czn.root / "b.dat").exists()


def test_czn_refuses_a_list_of_folders_only(czn):
    assert czn.run({"version_no": 11, "files": ["0|D|/data"]}) == (2, 10, 10)
    assert (czn.root / "a.exe").exists()


def test_czn_refuses_an_older_manifest_than_it_asked_for(czn):
    assert czn.run({"version_no": 9, "files": czn.rows}) == (2, 10, 10)


def test_czn_says_so_when_the_version_cannot_be_saved(czn, monkeypatch):
    write = czn_update.atomicfile.write

    def refuse(path, *args, **kwargs):
        if path == czn.upf:
            raise OSError("read-only")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(czn_update.atomicfile, "write", refuse)
    assert czn.run({"version_no": 11, "files": czn.rows}) == (1, 10, 10)


def _runner(root, name, *, whole):
    _put(root, f"{name}/proton")
    if whole:
        _put(root, f"{name}/files/bin/wine")
        for dll in runners._CORE_DLLS:
            _put(root, f"{name}/files/lib64/wine/x86_64-windows/{dll}")


@pytest.mark.parametrize(
    ("name", "whole", "used"),
    [
        ("GE-Proton11-7", True, True),
        ("GE-Proton11-7", False, False),
        ("GE-Proton11-7-custom", True, False),
    ],
)
def test_czn_uses_only_a_whole_copy_of_the_tested_runner(tmp_path, monkeypatch, name, whole, used):
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: tmp_path)
    monkeypatch.setattr(runners, "pinned_tag", lambda *_a: "GE-Proton11-7")
    _runner(tmp_path, name, whole=whole)
    mixin = RunnerMixin()
    mixin.ctx = SimpleNamespace(profile={})
    mixin._runners_dir = lambda: tmp_path

    found = mixin._installed_pinned("ge")

    assert found == (tmp_path / name if used else None)


# ---- the right game and version ---------------------------------------------
def _hoyo_fetch(branches):
    def fetch(url, _headers):
        if "game_ids" in url:
            return _json({"retcode": 0, "data": {"game_branches": branches}})
        game = "starrail" if "hkrpg_global" in url else "genshin"
        block = {"encryption": 0, "compression": 1, "url_prefix": f"{CDN}/{game}"}
        entries = [
            {
                "matching_field": name,
                "manifest": {"id": name},
                "manifest_download": block,
                "chunk_download": block,
                "stats": {"uncompressed_size": 10},
            }
            for name in ("game", "en-us")
        ]
        return _json({"retcode": 0, "data": {"manifests": entries}})

    return fetch


def _branch(biz, version, *, named=True):
    row = {
        "main": {"tag": version, "package_id": biz, "password": "x"},
        "pre_download": {"tag": version + ".9", "package_id": biz, "password": "x"},
    }
    if named:
        row["game"] = {"id": hoyo._SOPHON_GAME_IDS[biz], "biz": biz}
    return row


def test_hoyo_takes_the_row_of_the_game_it_asked_for():
    fetch = _hoyo_fetch([_branch("hkrpg_global", "4.0"), _branch("hk4e_global", "3.0")])

    assert hoyo.resolve("hk4e_global", fetch).version == "3.0"
    assert hoyo.resolve_predownload("hk4e_global", fetch).version == "3.0.9"


def test_hoyo_refuses_another_games_row():
    fetch = _hoyo_fetch([_branch("hkrpg_global", "4.0")])

    with pytest.raises(directdl.DirectError, match="hk4e_global"):
        hoyo.resolve("hk4e_global", fetch)


def test_hoyo_takes_a_single_row_without_a_name():
    fetch = _hoyo_fetch([_branch("hk4e_global", "3.0", named=False)])

    assert hoyo.resolve("hk4e_global", fetch).version == "3.0"


@pytest.mark.parametrize(
    ("offered", "installed", "older"),
    [
        ("1.7 (17002)", "1.8 (18001)", True),
        ("1.8 (18001)", "1.8 (18005)", True),
        ("1.8 (18005)", "1.8 (18001)", False),
        ("1.8 (18001)", "1.8 (18001)", False),
        ("1.10 (110001)", "1.9 (19001)", False),
        ("1.8", "1.8 (18001)", False),
    ],
)
def test_versions_with_a_build_number_have_an_order(offered, installed, older):
    assert gameversion.version_older(offered, installed) is older


def test_dna_refuses_an_older_client():
    def fetch(url, _headers):
        if url.endswith("VersionManifest.json"):
            return _json(
                {
                    "latest_version": "17002",
                    "latest_version_number": "1.7",
                    "min_supported_version": "16000",
                }
            )
        return _json({"hdiff_file": {"name": "full_17002.hdiff", "md5": "a" * 32, "size": 5}})

    game = object.__new__(DnaBackend)
    game._read_version_file = lambda: {"version": "1.8 (18001)"}
    with pytest.raises(BackendError, match="older"):
        game._refuse_downgrade(dna.resolve(fetch, installed_build="18001").version)


@pytest.mark.parametrize("version", ["1.0.0.0", "1.0.0.0-hotfix"])
def test_silver_palace_keeps_its_own_patches_after_a_hotfix_list(tmp_path, version):
    _put(tmp_path, silverpalace.GAME_VERSION_FILE, b"1.0.0.17")
    names = (silverpalace.GAME_VERSION_FILE, silverpalace.GAME_PACKS_DIR + "gone.pak")
    plan = directdl.Plan(
        silverpalace.GAME_TAG,
        version,
        files=tuple(directdl.RemoteFile(n, f"{CDN}/x", size=1, md5="a" * 32) for n in names),
        exe=silverpalace.GAME_EXE,
    )

    left = silverpalace.leave_to_game(plan, tmp_path, recorded=version)

    assert left.keep_paths == set(names)


def test_an_undo_never_mixes_two_game_versions(tmp_path):
    tool = externalpatch.CPDD_EN
    _put(tmp_path, tool.marker, b"English")
    record = externalpatch.ExternalRecord(
        tool.id,
        "v1",
        "a" * 64,
        "2",
        {tool.marker: hashlib.sha256(b"English").hexdigest()},
        marker_sha256=hashlib.sha256(b"original").hexdigest(),
    )
    said, repaired = [], []
    game = SimpleNamespace(
        plan=lambda: directdl.Plan(
            "azur", "1", files=(directdl.RemoteFile(tool.marker, CDN, size=1, md5="a" * 32),)
        ),
        repair_files=lambda *a, **k: repaired.append(a),
        _installed_version=lambda: "2",
        info=said.append,
    )

    assert externalops._try_repair_restore(game, tool, tmp_path, record) is False
    assert not repaired and "version" in said[-1]


# ---- the maintenance banner -------------------------------------------------
@pytest.mark.parametrize("zone", ["UTC-7", "UTC\u22127"])
def test_a_typographic_minus_is_a_minus(zone):
    def ms(text):
        return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)

    window = maintenance.parse_wuwa(
        "Maintenance",
        f"Maintenance Time: 2026-12-21 01:00 ~ 05:00 ({zone})",
        ms("2026-12-20"),
    )

    assert window.start_ms == ms("2026-12-21 08:00")
