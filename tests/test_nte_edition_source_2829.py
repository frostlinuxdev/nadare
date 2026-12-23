# SPDX-License-Identifier: GPL-3.0-or-later
"""#2829: NTE's HD edition is a list of its own, on the branch beside the UHD one.

Both editions name their files ``Client/...``. The HD plan puts them under ``hd/``, where the
publisher's launcher keeps that edition, and has records of its own, so a sync of one edition
never takes the other one's files for leftovers.
"""

from __future__ import annotations

import dataclasses
import hashlib

import pytest
from _httpserver import Server
from test_nte_16_tags_2580 import BASE, MOVIE, V16, content, paths
from test_nte_predownload_2856 import cfg
from test_nte_source import CDNS, RES, RES150, FakeFetch, fx

from nadare.core import directdl as dd
from nadare.core import lastdiff
from nadare.core.sources import nte

ROOT = "https://ntecdn1.perfectworld.com/clientRes/PC_160_SD"


def routes(live: bytes, hd: bytes, version: str, *, root: str = RES) -> dict:
    return {
        nte.ENTRY_CONFIG_URL: fx("nte_config_entry.xml"),
        RES + "/Version/Windows/config.xml": live,
        root + "_SD/Version/Windows/config.xml": hd,
        f"{root}_SD/Version/Windows/version/{version}/ResList.bin.zip": fx("nte_ResList.bin.zip"),
    }


def test_hd_comes_from_the_branch_beside_the_live_one_with_its_own_version():
    fetch = FakeFetch(routes(cfg("1.4.11"), cfg("1.4.10"), "1.4.10"))
    plan = nte.resolve(fetch, edition="hd")
    assert (plan.version, plan.game_tag, plan.exe) == ("1.4.10", "nte-hd", "hd/" + nte.EXE)
    assert paths(plan) and all(p.startswith("hd/Client/") for p in paths(plan))
    assert all(f.url.startswith(RES + "_SD/Res/") for f in plan.files)
    assert all(a.source.url.startswith(RES + "_SD/Res/") for a in plan.archives)


def test_hd_follows_the_hand_over_to_a_newer_branch():
    table = routes(cfg("1.4.11", hand_on="PC_150"), cfg("1.5.4"), "1.5.4", root=RES150)
    table[RES150 + "/Version/Windows/config.xml"] = cfg("1.5.5")
    assert nte.resolve(FakeFetch(table), edition="hd").version == "1.5.4"


def test_a_missing_hd_branch_never_gives_the_uhd_game():
    table = {
        nte.ENTRY_CONFIG_URL: fx("nte_config_entry.xml"),
        RES + "/Version/Windows/config.xml": cfg("1.4.11"),
        f"{RES}/Version/Windows/version/1.4.11/ResList.bin.zip": fx("nte_ResList.bin.zip"),
    }

    def fetch(url, headers=None):
        url = url.replace(CDNS[1], CDNS[0])
        if url not in table:
            raise dd.DirectError(f"404 {url}")
        return table[url]

    with pytest.raises(dd.DirectError, match="_SD"):
        nte.resolve(fetch, edition="hd")


def test_an_unknown_edition_is_refused():
    with pytest.raises(dd.DirectError):
        nte.resolve(FakeFetch({}), edition="../x")


def test_the_uhd_plan_is_what_it_was():
    plan = nte.plan_from_xml(V16, ROOT, "1.6.4", tags="all")
    assert (plan.game_tag, plan.exe) == ("nte", nte.EXE)
    assert all(p.startswith("Client/") for p in paths(plan))


def test_the_next_hd_version_is_found_beside_the_offered_branch():
    live = cfg("1.4.11", pre=("PC_150", "1.5.5", "start"))
    table = routes(live, cfg("1.5.4"), "1.5.4", root=RES150)
    table[RES + "_SD/Version/Windows/config.xml"] = cfg("1.4.10")
    plan = nte.resolve_predownload(FakeFetch(table), edition="hd")
    assert plan is not None and (plan.version, plan.game_tag) == ("1.5.4", "nte-hd")


def test_the_hd_branchs_own_offer_wins():
    live = cfg("1.4.11", pre=("PC_150", "1.5.5", "start"))
    table = routes(live, cfg("1.5.9"), "1.5.3", root=RES150)
    table[RES + "_SD/Version/Windows/config.xml"] = cfg(
        "1.4.10", pre=("PC_150_SD", "1.5.3", "start")
    )
    plan = nte.resolve_predownload(FakeFetch(table), edition="hd")
    assert plan is not None and plan.version == "1.5.3"


def test_no_open_window_means_no_hd_predownload():
    table = routes(cfg("1.4.11"), cfg("1.4.10"), "1.4.10")
    assert nte.resolve_predownload(FakeFetch(table), edition="hd") is None


def test_the_records_of_the_two_editions_have_different_names():
    xml = fx("nte_ResList.bin.zip")
    fetch = FakeFetch(routes(cfg("1.4.11"), cfg("1.4.10"), "1.4.10"))
    hd = nte.resolve(fetch, edition="hd")
    uhd = nte.resolve(
        FakeFetch(
            {
                nte.ENTRY_CONFIG_URL: fx("nte_config_entry.xml"),
                RES + "/Version/Windows/config.xml": cfg("1.4.11"),
                f"{RES}/Version/Windows/version/1.4.11/ResList.bin.zip": xml,
            }
        )
    )
    assert hd.archives and not {a.name for a in hd.archives} & {a.name for a in uhd.archives}


def test_a_patch_row_names_the_file_in_the_hd_folder():
    data = content(BASE)
    new = f"{hashlib.md5(data).hexdigest()}.{len(data)}"
    row = f'<Patch oldfile="{"0" * 32}.9" newfile="{new}" patch="{"2" * 32}.5"/>'
    listed = f"<PatchList>{row}</PatchList>"
    plan = nte.plan_from_xml(V16, ROOT, "1.6.3", tags="all", edition="hd", patches=listed)
    assert [r.path for r in lastdiff.rows_of(plan)] == ["hd/" + BASE]


def _sync(plan: dd.Plan, dest) -> None:
    server = Server({f"/{f.md5}": content(f.path) for f in plan.files})
    try:
        files = tuple(dataclasses.replace(f, url=f"{server.url}/{f.md5}") for f in plan.files)
        dd.sync(dataclasses.replace(plan, files=files), dest)
    finally:
        server.close()


def _plan(edition: str, version: str, xml: str = V16) -> dd.Plan:
    return nte.plan_from_xml(xml, ROOT, version, tags="all", edition=edition)


def test_each_edition_updates_without_touching_the_other(tmp_path):
    _sync(_plan("uhd", "1.6.4"), tmp_path)
    _sync(_plan("hd", "1.6.3"), tmp_path)
    assert (tmp_path / MOVIE).is_file() and (tmp_path / "hd" / MOVIE).is_file()

    smaller = V16.replace(V16[V16.index('<BaseVersion tag="MoviesTag"') :], "</ResList>")
    _sync(_plan("hd", "1.6.5", smaller), tmp_path)
    assert (tmp_path / MOVIE).is_file() and not (tmp_path / "hd" / MOVIE).exists()
    _sync(_plan("uhd", "1.6.5", smaller), tmp_path)
    assert not (tmp_path / MOVIE).exists()
    assert (tmp_path / nte.EXE).is_file() and (tmp_path / "hd" / nte.EXE).is_file()
