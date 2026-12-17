# SPDX-License-Identifier: GPL-3.0-or-later
"""#2081: PGR live config.size hint (73.04 GB fallback, 7.0.0) and Kuro CDN ordering/failover."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import direct, direct_games
from nadare.core import directdl as dd
from nadare.core import diskspace, kuropatch
from nadare.core.sources import kuro, pgr, wuwa

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"
GB = 10**9

# Recorded from live PGR 4.9.0 index.json (config.size = 68,417,752,404 B = 68.42 GB).
LIVE_PGR_490_SIZE = 68_417_752_404


def _pgr_index(size: object = LIVE_PGR_490_SIZE) -> dict:
    data = json.loads((FIXTURES / "pgr_index.json").read_text())
    if size is _MISSING:
        data["default"]["config"].pop("size", None)
    else:
        data["default"]["config"]["size"] = size
    return data


_MISSING = object()


def _fetch_from(routes: dict[str, bytes], seen: list[str] | None = None):
    def fetch(url: str, headers=None) -> bytes:
        if seen is not None:
            seen.append(url)
        if url not in routes:
            raise dd.DirectError(f"HTTP 503 for {url}")
        return routes[url]

    return fetch


# ---------------------------------------------------------------------------
# Item 1: PGR size hint from live config.size + 73.04 GB fallback constant
# ---------------------------------------------------------------------------


def test_pgr_fallback_constant_is_the_7_0_0_size():
    # 7.0.0 on Kuro's bundle index: 73,039,152,231 bytes (#2378).
    assert direct_games.PGR_BYTES == int(73.04 * GB)
    assert direct.PgrBackend.install_size_hint == direct_games.PGR_BYTES
    notice_text, _, _ = direct.PgrBackend.page_notice
    assert diskspace.human_size(direct_games.PGR_BYTES) in notice_text


def test_pgr_notice_does_not_describe_the_cdn_token():
    notice_text, _, _ = direct.PgrBackend.page_notice
    assert "token" not in notice_text.lower()
    assert "official launcher" not in notice_text.lower()


def test_pgr_size_hint_reads_live_config_size_without_fetching_index_file():
    index_data = _pgr_index(LIVE_PGR_490_SIZE)
    seen: list[str] = []
    fetch = _fetch_from({pgr.index_url(): json.dumps(index_data).encode()}, seen)

    size = pgr.size_hint(fetch=fetch, fallback=direct_games.PGR_BYTES)

    assert size == LIVE_PGR_490_SIZE
    # The bundle index is asked first; without it the token index's config.size is used.
    assert seen == [pgr.BUNDLE_INDEX_URL, pgr.index_url()]


@pytest.mark.parametrize("bad_size", [_MISSING, None, 0, -10, "not-a-number", True, False])
def test_pgr_size_hint_falls_back_when_config_size_missing_or_invalid(bad_size):
    index_data = _pgr_index(bad_size)
    fetch = _fetch_from({pgr.index_url(): json.dumps(index_data).encode()})

    size = pgr.size_hint(fetch=fetch, fallback=direct_games.PGR_BYTES)

    assert size == direct_games.PGR_BYTES


def test_pgr_size_hint_falls_back_when_index_unreachable():
    def offline(url: str, headers=None) -> bytes:
        raise dd.DirectError("network unreachable")

    assert pgr.size_hint(fetch=offline, fallback=direct_games.PGR_BYTES) == direct_games.PGR_BYTES


def test_pgr_backend_caches_config_size_from_plan(tmp_path):
    backend = direct.PgrBackend(
        make_context(tmp_path, "direct-pgr", {"prefix": str(tmp_path / "pfx")})
    )
    # Offline / uncached: live_install_size is 0 so callers fall back to install_size_hint.
    assert diskspace.live_install_size(backend) == 0

    # With live config.size in index.json, the cached size uses config.size even when the
    # fixture's truncated indexFile.json sums to much less.
    index_data = _pgr_index(LIVE_PGR_490_SIZE)
    cfg = index_data["default"]["config"]
    best = "https://zspms-txcdn-gamestarter.kurogame.net/"
    routes = {
        pgr.index_url(): json.dumps(index_data).encode(),
        best + cfg["indexFile"]: (FIXTURES / "pgr_indexFile.json").read_bytes(),
    }
    backend._load_manifest = lambda: pgr.resolve(_fetch_from(routes))
    backend.refresh_published_version()

    assert backend.published_install_sizes() == (LIVE_PGR_490_SIZE, LIVE_PGR_490_SIZE)
    assert diskspace.live_install_size(backend) == LIVE_PGR_490_SIZE


def test_pgr_backend_falls_back_to_plan_size_when_config_size_absent(tmp_path):
    backend = direct.PgrBackend(
        make_context(tmp_path, "direct-pgr", {"prefix": str(tmp_path / "pfx")})
    )
    index_no_size = _pgr_index(_MISSING)
    cfg = index_no_size["default"]["config"]
    best = "https://zspms-txcdn-gamestarter.kurogame.net/"
    routes = {
        pgr.index_url(): json.dumps(index_no_size).encode(),
        best + cfg["indexFile"]: (FIXTURES / "pgr_indexFile.json").read_bytes(),
    }
    resources = json.loads((FIXTURES / "pgr_indexFile.json").read_text())["resource"]
    expected_sum = sum(int(r["size"]) for r in resources)
    backend._load_manifest = lambda: pgr.resolve(_fetch_from(routes))
    backend.refresh_published_version()

    assert backend.published_install_sizes() == (expected_sum, expected_sum)


# ---------------------------------------------------------------------------
# Item 2: Kuro CDN ordering (ordered_cdns) and failover for PGR and WuWa
# ---------------------------------------------------------------------------


def test_ordered_cdns_orders_pgr_and_wuwa_by_priority_descending():
    pgr_cdns = json.loads((FIXTURES / "pgr_index.json").read_text())["default"]["cdnList"]
    assert kuro.ordered_cdns(pgr_cdns) == (
        "https://zspms-txcdn-gamestarter.kurogame.net/",
        "https://zspms-akcdn-gamestarter.pgr-game.com/",
        "https://zspms-volcdn-gamestarter.kurogame.net/",
    )

    wuwa_cdns = json.loads((FIXTURES / "wuwa_index.json").read_text())["default"]["cdnList"]
    assert kuro.ordered_cdns(wuwa_cdns) == (
        "https://hw-pcdownload-aws.aki-game.net/",
        "https://hw-pcdownload-akamai.aki-game.net/",
        "https://hw-pcdownload-qcloud.aki-game.net/",
        "https://pcdownload-huoshan.aki-game.net/",
    )


def test_ordered_cdns_preserves_ties_deduplicates_and_rejects_bad_entries():
    tied = [
        {"P": 100, "url": "https://first.example/"},
        {"P": 500, "url": "https://top.example/"},
        {"P": 100, "url": "https://second.example/"},
        {"P": 10, "url": "https://top.example/"},
    ]
    assert kuro.ordered_cdns(tied) == (
        "https://top.example/",
        "https://first.example/",
        "https://second.example/",
    )

    for bad in (
        [],
        "not-a-list",
        [{"P": 1}],
        [{"url": "https://only-url.example/"}],
        [{"P": True, "url": "https://bool-p.example/"}],
        [{"P": 10, "url": "http://insecure.example/"}],
    ):
        with pytest.raises(dd.DirectError):
            kuro.ordered_cdns(bad)


def test_pgr_fails_over_to_backup_cdn_when_primary_fails():
    index_data = _pgr_index(LIVE_PGR_490_SIZE)
    cfg = index_data["default"]["config"]
    primary = "https://zspms-txcdn-gamestarter.kurogame.net/"
    backup = "https://zspms-akcdn-gamestarter.pgr-game.com/"
    seen: list[str] = []
    routes = {
        pgr.index_url(): json.dumps(index_data).encode(),
        # Primary CDN omitted -> fails with DirectError; backup (P=2177) serves indexFile.
        backup + cfg["indexFile"]: (FIXTURES / "pgr_indexFile.json").read_bytes(),
    }

    plan = pgr.resolve_legacy(_fetch_from(routes, seen))

    assert seen == [
        pgr.index_url(),
        primary + cfg["indexFile"],
        backup + cfg["indexFile"],
    ]
    assert plan.files[0].url.startswith(backup)
    assert plan.extra[kuropatch.EXTRA_KEY]["root"] == backup

    # When all CDNs fail, DirectError is raised after trying every CDN in priority order.
    all_fail_seen: list[str] = []
    with pytest.raises(dd.DirectError):
        pgr.resolve_legacy(
            _fetch_from({pgr.index_url(): json.dumps(index_data).encode()}, all_fail_seen)
        )
    assert all_fail_seen == [
        pgr.index_url(),
        primary + cfg["indexFile"],
        backup + cfg["indexFile"],
        "https://zspms-volcdn-gamestarter.kurogame.net/" + cfg["indexFile"],
    ]


def test_wuwa_bundle_and_legacy_fail_over_to_backup_cdn():
    # Bundle index (WuWa 3.0+) with 4 CDNs matching live WuWa priority shape.
    bundle_index = {
        "cdnList": [
            {"P": 0, "url": "https://pcdownload-huoshan.aki-game.net/"},
            {"P": 13416, "url": "https://hw-pcdownload-qcloud.aki-game.net/"},
            {"P": 2177, "url": "https://hw-pcdownload-akamai.aki-game.net/"},
            {"P": 7276, "url": "https://hw-pcdownload-aws.aki-game.net/"},
        ],
        "resourcePacks": {
            "common": {
                "version": "3.8.0",
                "indexFile": "launcher/G153/3.8.0/common/indexFile.json",
                "baseUrl": "launcher/G153/3.8.0/zip/",
            },
            "hd": {
                "version": "3.8.0",
                "indexFile": "launcher/G153/3.8.0/hd/indexFile.json",
                "baseUrl": "launcher/G153/3.8.0/zip/",
            },
        },
        "bundles": {"HD": {"resourcePacks": ["common", "hd"]}},
    }
    common_list = json.dumps(
        {"resource": [{"dest": "Wuthering Waves.exe", "md5": "a" * 32, "size": 100}]}
    ).encode()
    hd_list = json.dumps(
        {"resource": [{"dest": "Client/Content/HD/pak0.pak", "md5": "b" * 32, "size": 200}]}
    ).encode()
    primary = "https://hw-pcdownload-qcloud.aki-game.net/"
    backup = "https://hw-pcdownload-aws.aki-game.net/"
    seen: list[str] = []
    routes = {
        wuwa.BUNDLE_INDEX_URL: json.dumps(bundle_index).encode(),
        backup + "launcher/G153/3.8.0/common/indexFile.json": common_list,
        backup + "launcher/G153/3.8.0/hd/indexFile.json": hd_list,
    }

    plan = wuwa.resolve(_fetch_from(routes, seen), quality="hd")

    assert seen[1:3] == [
        primary + "launcher/G153/3.8.0/common/indexFile.json",
        backup + "launcher/G153/3.8.0/common/indexFile.json",
    ]
    assert all(f.url.startswith(backup) for f in plan.files)

    # WuWa legacy index also fails over across its recorded 4-CDN list.
    legacy_idx = json.loads((FIXTURES / "wuwa_index.json").read_text())
    legacy_cfg = legacy_idx["default"]["config"]
    legacy_backup = "https://hw-pcdownload-akamai.aki-game.net/"
    legacy_routes = {
        wuwa.INDEX_URL: json.dumps(legacy_idx).encode(),
        legacy_backup + legacy_cfg["indexFile"]: (FIXTURES / "wuwa_indexFile.json").read_bytes(),
    }
    legacy_plan = wuwa.resolve_legacy(_fetch_from(legacy_routes))
    assert legacy_plan.files[0].url.startswith(legacy_backup)


# ---------------------------------------------------------------------------
# Nearest neighbouring case: predownload + kuropatch compatibility
# ---------------------------------------------------------------------------


def test_predownload_and_kuropatch_unaffected_by_cdn_ordering_and_index_size():
    index_data = _pgr_index(LIVE_PGR_490_SIZE)
    pre_cfg = copy.deepcopy(index_data["default"]["config"])
    pre_cfg["version"] = "4.10.0"
    pre_cfg["size"] = 69_000_000_000
    # Predownload block without its own cdnList must inherit default.cdnList.
    index_data["predownload"] = {"config": pre_cfg}
    best = "https://zspms-txcdn-gamestarter.kurogame.net/"
    routes = {
        pgr.index_url(): json.dumps(index_data).encode(),
        best + pre_cfg["indexFile"]: (FIXTURES / "pgr_indexFile.json").read_bytes(),
    }

    pre_plan = pgr.resolve_predownload(_fetch_from(routes))
    assert pre_plan is not None
    assert pre_plan.version == "4.10.0"
    assert pre_plan.extra[kuro.INDEX_SIZE_KEY] == 69_000_000_000
    assert pre_plan.extra[kuropatch.EXTRA_KEY]["root"] == best
    # kuropatch.published_size still reads patchConfig from plan.extra cleanly.
    pub = kuropatch.published_size(pre_plan, "4.7.0")
    assert pub.download_bytes == 10_964_512_263

    # WuWa bundle without a predownload block still returns None cleanly.
    bundle_no_pre = {
        "cdnList": [{"P": 1, "url": "https://cdn.example/"}],
        "resourcePacks": {},
        "bundles": {},
    }
    assert (
        kuro.resolve_bundle(
            wuwa.BUNDLE_INDEX_URL,
            game_tag="wuwa",
            exe=wuwa.EXE,
            tier="hd",
            fetch=_fetch_from({wuwa.BUNDLE_INDEX_URL: json.dumps(bundle_no_pre).encode()}),
            predownload=True,
        )
        is None
    )


def _suffix(url: str, root: str) -> str:
    assert url.startswith(root)
    return url[len(root) :]


def test_every_file_lists_the_other_cdns_as_mirrors_in_priority_order():
    """A CDN that dies mid-download is replaced per file by the next one (#2081, #2118)."""
    index_data = _pgr_index(LIVE_PGR_490_SIZE)
    cfg = index_data["default"]["config"]
    primary = "https://zspms-txcdn-gamestarter.kurogame.net/"
    backup = "https://zspms-akcdn-gamestarter.pgr-game.com/"
    third = "https://zspms-volcdn-gamestarter.kurogame.net/"
    routes = {
        pgr.index_url(): json.dumps(index_data).encode(),
        backup + cfg["indexFile"]: (FIXTURES / "pgr_indexFile.json").read_bytes(),
    }
    plan = pgr.resolve(_fetch_from(routes))
    for one in plan.files:
        rest = _suffix(one.url, backup)
        assert one.mirrors == (primary + rest, third + rest)

    bundle_index = {
        "cdnList": [
            {"P": 0, "url": "https://pcdownload-huoshan.aki-game.net/"},
            {"P": 13416, "url": "https://hw-pcdownload-qcloud.aki-game.net/"},
            {"P": 2177, "url": "https://hw-pcdownload-akamai.aki-game.net/"},
        ],
        "resourcePacks": {
            "common": {
                "version": "3.8.0",
                "indexFile": "launcher/G153/3.8.0/common/indexFile.json",
                "baseUrl": "launcher/G153/3.8.0/zip/",
            },
        },
        "bundles": {"HD": {"resourcePacks": ["common"]}},
    }
    first = "https://hw-pcdownload-qcloud.aki-game.net/"
    listing = json.dumps(
        {"resource": [{"dest": "Wuthering Waves.exe", "md5": "a" * 32, "size": 100}]}
    ).encode()
    plan = wuwa.resolve(
        _fetch_from(
            {
                wuwa.BUNDLE_INDEX_URL: json.dumps(bundle_index).encode(),
                first + "launcher/G153/3.8.0/common/indexFile.json": listing,
            }
        ),
        quality="hd",
    )
    rest = _suffix(plan.files[0].url, first)
    assert plan.files[0].mirrors == (
        "https://hw-pcdownload-akamai.aki-game.net/" + rest,
        "https://pcdownload-huoshan.aki-game.net/" + rest,
    )


def test_a_single_cdn_gives_no_mirrors():
    index_data = _pgr_index(LIVE_PGR_490_SIZE)
    index_data["default"]["cdnList"] = index_data["default"]["cdnList"][:1]
    only = index_data["default"]["cdnList"][0]["url"]
    cfg = index_data["default"]["config"]
    routes = {
        pgr.index_url(): json.dumps(index_data).encode(),
        only + cfg["indexFile"]: (FIXTURES / "pgr_indexFile.json").read_bytes(),
    }
    plan = pgr.resolve(_fetch_from(routes))
    assert all(one.mirrors == () for one in plan.files)
