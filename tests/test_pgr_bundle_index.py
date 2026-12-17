# SPDX-License-Identifier: GPL-3.0-or-later
"""Punishing: Gray Raven reads Kuro's bundle index first, the older token index as fallback.

Kuro's launcher 3.2 moved PGR to the bundle index (one ``default`` pack). PGR 7.0.0 was
published only there while the older token index still said 4.9.0, so a Nadare reading only
the older index never offered the update.
"""

from __future__ import annotations

import json

import pytest

from nadare.core import directdl as dd
from nadare.core import kuropatch
from nadare.core.sources import kuro, pgr

ROOT = "https://cdn-high.example/"
LOW = "https://cdn-low.example/"
NEW_SIZE = 73_039_152_230  # even, so two equal files add up to it


def _bundle_index(*, predownload: dict | None = None, bundles: bool = True) -> dict:
    pack = {
        "version": "7.0.0",
        "indexFile": "launcher/game/G143/50004/7.0.0/x/default/indexFile.json",
        "indexFileMd5": "0" * 32,
        "baseUrl": "launcher/game/G143/50004/7.0.0/x/zip/",
        "size": NEW_SIZE,
        "patchConfig": [
            {
                "version": "4.9.0",
                "indexFile": "launcher/game/G143/50004/7.0.0/x/default/4.9.0/indexFile.json",
                "baseUrl": "launcher/game/G143/50004/7.0.0/x/default/4.9.0/resources",
                "size": 7_167_165_025,
            },
            {
                "version": "4.8.0",
                "indexFile": "launcher/game/G143/50004/7.0.0/x/default/4.8.0/indexFile.json",
                "baseUrl": "launcher/game/G143/50004/7.0.0/x/default/4.8.0/resources",
                "size": 71_475_295_250,
            },
        ],
    }
    index: dict = {
        "cdnList": [{"P": 1, "url": LOW}, {"P": 9, "url": ROOT}],
        "resourcePacks": {"default": pack},
    }
    if bundles:
        index["bundles"] = {"default": {"resourcePacks": ["default"]}}
    if predownload is not None:
        index["predownload"] = predownload
    return index


def _old_index() -> dict:
    return {
        "default": {
            "cdnList": [{"P": 9, "url": ROOT}],
            "config": {
                "version": "4.9.0",
                "indexFile": "launcher/game/G143/50015/4.9.0/old/indexFile.json",
                "baseUrl": "launcher/game/G143/50015/4.9.0/old/zip/",
                "size": 68_417_752_404,
            },
        }
    }


def _files(names: list[str]) -> bytes:
    size = NEW_SIZE // len(names)
    return json.dumps(
        {"resource": [{"dest": d, "md5": f"{i:032x}", "size": size} for i, d in enumerate(names)]}
    ).encode()


def _routes(*, bundle: dict | None) -> dict[str, bytes]:
    routes = {
        pgr.index_url(): json.dumps(_old_index()).encode(),
        ROOT + "launcher/game/G143/50015/4.9.0/old/indexFile.json": _files(["PGR.exe", "old.pak"]),
        ROOT + "launcher/game/G143/50004/7.0.0/x/default/indexFile.json": _files(
            ["PGR.exe", "new.pak"]
        ),
    }
    if bundle is not None:
        routes[pgr.BUNDLE_INDEX_URL] = json.dumps(bundle).encode()
    return routes


def _fetch(routes):
    def fetch(url, headers=None):
        try:
            return routes[url]
        except KeyError:
            raise dd.DirectError(f"HTTP 404 for {url}") from None

    return fetch


def test_bundle_index_url_is_the_launcher_3_2_global_one():
    assert pgr.BUNDLE_INDEX_URL == (
        "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/"
        "50004_P7xcUZnEr1AXIGON25E6KjpOgTlVrg6e/G143/en/index.json"
    )


def test_resolve_prefers_the_bundle_index_over_the_stale_older_one():
    plan = pgr.resolve(_fetch(_routes(bundle=_bundle_index())))
    assert plan.version == "7.0.0"
    assert [f.path for f in plan.files] == ["PGR.exe", "new.pak"]
    assert plan.exe == "PGR.exe" and plan.game_tag == "pgr"
    assert plan.files[1].url.startswith(ROOT + "launcher/game/G143/50004/7.0.0/x/zip/")


def test_bundle_plan_keeps_the_live_size_for_the_store_and_disk_checks():
    plan = pgr.resolve(_fetch(_routes(bundle=_bundle_index())))
    assert plan.extra[kuro.INDEX_SIZE_KEY] == NEW_SIZE


@pytest.mark.parametrize(
    "bundle",
    [None, {"cdnList": []}],
    ids=["missing", "damaged"],
)
def test_resolve_falls_back_to_the_older_token_index(bundle):
    plan = pgr.resolve(_fetch(_routes(bundle=bundle)))
    assert plan.version == "4.9.0"
    assert [f.path for f in plan.files] == ["PGR.exe", "old.pak"]


def _bundle_with(**changes) -> dict:
    index = _bundle_index()
    index.update(changes)
    return index


@pytest.mark.parametrize(
    "routes",
    [
        # The bundle index names 7.0.0 but its file list cannot be read.
        {k: v for k, v in _routes(bundle=_bundle_index()).items() if "50004/7.0.0" not in k},
        # No "bundles" block, though the pack says 7.0.0.
        _routes(bundle=_bundle_index(bundles=False)),
        # The pack list changed shape.
        _routes(bundle=_bundle_with(bundles={"default": {"resourcePacks": [{"name": "default"}]}})),
    ],
    ids=["file-list-down", "no-bundles", "pack-list-shape"],
)
def test_no_fallback_to_an_older_version_than_the_bundle_index_names(routes):
    # PGR has no reader for a folder's own version, so an imported 7.0.0 folder has no record;
    # a 4.9.0 plan from the older index would sync over it (#1960, #2378).
    with pytest.raises(dd.DirectError, match="7.0.0"):
        pgr.resolve(_fetch(routes))


def test_an_empty_bundle_file_list_is_refused():
    routes = _routes(bundle=_bundle_index())
    routes[ROOT + "launcher/game/G143/50004/7.0.0/x/default/indexFile.json"] = b'{"resource": []}'
    with pytest.raises(dd.DirectError):
        pgr.resolve(_fetch(routes))


def test_predownload_with_an_odd_pack_list_falls_back_without_a_crash():
    block = {"cdnList": [{"P": 9, "url": ROOT}], "resourcePacks": {"default": {"version": "7.1.0"}}}
    bundle = _bundle_with(
        bundles={"default": {"resourcePacks": [{"name": "default"}]}}, predownload=block
    )
    assert pgr.resolve_predownload(_fetch(_routes(bundle=bundle))) is None


def test_an_installed_4_9_0_gets_the_publishers_patch_from_the_bundle_index():
    plan = pgr.resolve(_fetch(_routes(bundle=_bundle_index())))
    diff = "4.9.0_7.0.0_group_0.krpdiff"
    listing = {
        "resource": [{"dest": diff, "md5": "a" * 32, "size": 52}],
        "groupInfos": [
            {
                "dest": diff,
                "srcFiles": [{"dest": "new.pak", "md5": "b" * 32, "size": 9}],
                "dstFiles": [{"dest": "new.pak", "md5": "c" * 32, "size": 10}],
            }
        ],
        "deleteFiles": ["old.pak"],
        "applyTypes": ["group"],
    }
    routes = {
        ROOT + "launcher/game/G143/50004/7.0.0/x/default/4.9.0/indexFile.json": json.dumps(
            listing
        ).encode()
    }
    patches = kuropatch.prepare(plan, "4.9.0", _fetch(routes))
    assert len(patches.groups) == 1, "the 4.9.0 -> 7.0.0 patch must be found"
    assert patches.groups[0].patch.url == (
        ROOT + "launcher/game/G143/50004/7.0.0/x/default/4.9.0/resources/" + diff
    )
    assert patches.deletes == ("old.pak",)
    assert patches.publisher_bytes == 7_167_165_025


def test_an_older_install_without_a_patch_entry_falls_back_to_whole_files():
    plan = pgr.resolve(_fetch(_routes(bundle=_bundle_index())))
    patches = kuropatch.prepare(plan, "3.5.0", _fetch({}))
    assert not patches.groups


def test_predownload_reads_the_bundle_index():
    block = {
        "cdnList": [{"P": 9, "url": ROOT}],
        "resourcePacks": {
            "default": {
                "version": "7.1.0",
                "indexFile": "launcher/game/G143/50004/7.1.0/y/default/indexFile.json",
                "baseUrl": "launcher/game/G143/50004/7.1.0/y/zip/",
                "size": 1,
            }
        },
    }
    routes = _routes(bundle=_bundle_index(predownload=block))
    routes[ROOT + "launcher/game/G143/50004/7.1.0/y/default/indexFile.json"] = _files(["PGR.exe"])
    plan = pgr.resolve_predownload(_fetch(routes))
    assert plan is not None and plan.version == "7.1.0"


def test_no_predownload_in_the_bundle_index_means_none():
    assert pgr.resolve_predownload(_fetch(_routes(bundle=_bundle_index()))) is None


def test_size_hint_reads_the_bundle_index_first():
    assert pgr.size_hint(_fetch(_routes(bundle=_bundle_index()))) == NEW_SIZE


def test_size_hint_falls_back_to_the_older_index():
    assert pgr.size_hint(_fetch(_routes(bundle=None))) == 68_417_752_404
