# SPDX-License-Identifier: GPL-3.0-or-later
"""#1966: the publisher's update size before the click.

Kuro's patch index says what its own update downloads (``patchConfig.size``) and how much
free space it needs (``ext.requiredDiskSpace``); a Sophon package says the same with
``stats.compressed_size`` and ``stats.uncompressed_size``. Nadare used to show those only
after the update finished. The background check now caches them with the published version,
the game page reads them from the cache (never the network), and an update that cannot fit
is refused before anything downloads.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import direct, direct_games, winegame
from nadare.backends.winegame_parts import sizes
from nadare.core import directdl as dd
from nadare.core import diskspace, gamefacts, kuropatch
from nadare.core.backends import BackendError
from nadare.core.sources import endfield, hoyo, kuro

GB = 10**9
FIXTURES = Path(__file__).parent / "fixtures" / "catalog"

CDN = "https://cdn-a.example/"
BUNDLE = "https://index.example/G153/official/index.json"
INSTALLED = "3.7.2"

#: The installed version's own update, and an older one it must not use.
PATCH = [
    {
        "version": "3.7.0",
        "indexFile": "g/3.8.0/p/3.7.0.json",
        "baseUrl": "g/3.8.0/p/3.7.0/",
        "size": 9 * GB,
        "ext": {"requiredDiskSpace": 30 * GB},
    },
    {
        "version": INSTALLED,
        "indexFile": "g/3.8.0/p/3.7.2.json",
        "baseUrl": "g/3.8.0/p/3.7.2/",
        "size": 5 * GB,
        "ext": {"requiredDiskSpace": 20 * GB},
    },
]


def _index(patch=PATCH):
    return {
        "cdnList": [{"url": CDN, "P": 10, "K1": 1, "K2": 1}],
        "resourcePacks": {
            "common": {
                "version": "3.8.0",
                "indexFile": "g/3.8.0/indexFile.json",
                "baseUrl": "g/3.8.0/zip/",
                "size": 1,
                "unCompressSize": 1,
                "patchConfig": list(patch),
            }
        },
        "bundles": {"HD": {"resourcePacks": ["common"]}},
    }


def _bundle_plan(index):
    listing = json.dumps(
        {"resource": [{"dest": "a.pak", "md5": hashlib.md5(b"a").hexdigest(), "size": 1}]}
    ).encode()
    served = {BUNDLE: json.dumps(index).encode(), CDN + "g/3.8.0/indexFile.json": listing}

    def fetch(url, headers=None):
        try:
            return served[url]
        except KeyError:
            raise dd.DirectError(f"404 {url}") from None

    return kuro.resolve_bundle(
        BUNDLE, game_tag="wuwa", exe="W.exe", tier="hd", fetch=fetch
    )


def test_the_publisher_size_is_the_installed_versions_patch_entry():
    plan = _bundle_plan(_index())

    size = kuropatch.published_size(plan, INSTALLED)

    assert size.download_bytes == 5 * GB
    assert size.disk_bytes == 20 * GB


def test_a_version_without_a_patch_entry_publishes_no_size():
    plan = _bundle_plan(_index())

    assert kuropatch.published_size(plan, "0.1") == kuropatch.PublisherSize(0, 0)


def test_a_plan_without_kuro_patches_publishes_no_size():
    assert kuropatch.published_size(dd.Plan(game_tag="x", version="1"), INSTALLED) == (
        kuropatch.PublisherSize(0, 0)
    )


def test_prepare_keeps_the_publishers_free_space_need():
    plan = _bundle_plan(_index())
    listing = json.dumps({"resource": [], "groupInfos": [], "deleteFiles": []}).encode()

    patches = kuropatch.prepare(plan, INSTALLED, lambda url, headers=None: listing)

    assert patches.publisher_bytes == 5 * GB
    assert patches.publisher_disk_bytes == 20 * GB


def _hi3_plan():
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

    def fetch(url, headers=None):
        return routes[url]

    return hoyo.resolve("bh3_global", fetch), build


def test_a_sophon_package_keeps_the_publishers_download_size():
    plan, build = _hi3_plan()

    manifests = {m["matching_field"]: m for m in build["data"]["manifests"]}
    game = plan.sophon[0]
    assert game.compressed_size == int(manifests["game"]["stats"]["compressed_size"])
    assert game.size == int(manifests["game"]["stats"]["uncompressed_size"])


def _wuwa(tmp_path):
    return direct.WutheringWavesBackend(
        make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    )


def _installed(backend, version=INSTALLED, exe="Client/Binaries/Win64/Client-Win64-Shipping.exe"):
    root = backend.install_dir()
    (root / exe).parent.mkdir(parents=True, exist_ok=True)
    (root / exe).write_bytes(b"MZ")
    backend._write_version_file(version, backend.game_tag)


def _offline(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("this call must not touch the network")

    from nadare.core import download

    monkeypatch.setattr(download, "http_open", refuse)
    monkeypatch.setattr(winegame, "scan_pids", lambda *a, **k: [])


def test_the_status_names_the_update_size_from_the_cache(tmp_path, monkeypatch):
    backend = _wuwa(tmp_path)
    _installed(backend)
    backend._load_manifest = lambda: _bundle_plan(_index())
    backend.refresh_published_version()
    _offline(monkeypatch)

    status = backend.status()

    assert status.data["update_available"] is True
    assert status.data["latest_version"] == "3.8.0"
    assert status.data["update_download_bytes"] == 5 * GB
    assert status.data["update_disk_bytes"] == 20 * GB


def test_a_sophon_update_shows_no_size_until_its_delta_is_known(tmp_path, monkeypatch):
    """A package's stats weigh the whole game, not the patch: showing them would say 80 GiB
    for a 3 GiB update. The figures still size a fresh install."""
    plan, build = _hi3_plan()
    backend = direct.GenshinBackend(
        make_context(tmp_path, "direct-genshin", {"prefix": str(tmp_path / "pfx")})
    )
    _installed(backend, "9.0.0", "GenshinImpact.exe")
    backend._load_manifest = lambda: plan
    backend.refresh_published_version()
    _offline(monkeypatch)

    status = backend.status()

    assert "update_download_bytes" not in status.data
    assert "update_disk_bytes" not in status.data
    manifests = build["data"]["manifests"]
    assert backend.published_install_sizes() == (
        sum(int(m["stats"]["compressed_size"]) for m in manifests),
        sum(int(m["stats"]["uncompressed_size"]) for m in manifests),
    )


def test_a_kuro_game_with_no_patch_for_the_installed_version_shows_no_line(
    tmp_path, monkeypatch
):
    """The plan's total is a full install; only the publisher's own patch entry is a size."""
    backend = _wuwa(tmp_path)
    _installed(backend)
    backend._load_manifest = lambda: _bundle_plan(_index(patch=[PATCH[0]]))
    backend.refresh_published_version()
    _offline(monkeypatch)

    status = backend.status()

    assert status.data["update_available"] is True
    assert "update_download_bytes" not in status.data
    assert "update_disk_bytes" not in status.data


def test_figures_read_for_another_installed_version_are_not_shown(tmp_path, monkeypatch):
    backend = _wuwa(tmp_path)
    _installed(backend)
    backend._load_manifest = lambda: _bundle_plan(_index())
    backend.refresh_published_version()
    _installed(backend, "3.7.0")  # updated since the check wrote its figures
    _offline(monkeypatch)

    status = backend.status()

    assert "update_download_bytes" not in status.data


def test_the_update_size_line_says_both_numbers():
    assert gamefacts.update_size_line(
        {"update_download_bytes": 5 * GB, "update_disk_bytes": 20 * GB}
    ) == ("Update: about 4.7 GiB download, 20 GiB free needed during the update.")


def test_a_download_only_update_names_only_the_download():
    assert gamefacts.update_size_line({"update_download_bytes": 5 * GB}) == (
        "Update: about 4.7 GiB download."
    )


def test_no_cached_size_means_no_line():
    assert gamefacts.update_size_line({}) == ""
    assert gamefacts.update_size_line({"update_download_bytes": True}) == ""


def test_an_update_is_refused_before_download_when_free_space_is_short(tmp_path, monkeypatch):
    backend = _wuwa(tmp_path)
    _installed(backend)
    backend._load_manifest = lambda: _bundle_plan(_index())
    backend.refresh_published_version()
    _offline(monkeypatch)
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 1 * GB)
    monkeypatch.setattr(dd, "sync", lambda *a, **k: pytest.fail("the download started"))

    with pytest.raises(BackendError) as excinfo:
        backend.update()

    assert "Not enough disk space" in excinfo.value.message


def test_a_game_with_enough_room_is_not_refused(tmp_path, monkeypatch):
    backend = _wuwa(tmp_path)
    _installed(backend)
    backend._load_manifest = lambda: _bundle_plan(_index())
    backend.refresh_published_version()
    _offline(monkeypatch)
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 200 * GB)
    started = []
    monkeypatch.setattr(dd, "sync", lambda *a, **k: started.append(True) or {})

    backend.update()

    assert started == [True]


def test_the_game_page_shows_the_update_size(_one_qapplication):
    from PyQt6.QtWidgets import QApplication

    from nadare.core.backends import Status
    from nadare.gui.game_view import GameView

    page = GameView()
    page.set_profile("wuwa", {"title": "Wuthering Waves", "backend": "direct-wuwa"})
    page.set_status(
        Status(
            "installed",
            version="3.7.2",
            data={
                "update_available": True,
                "latest_version": "3.8.0",
                "update_download_bytes": 5 * GB,
                "update_disk_bytes": 20 * GB,
            },
        )
    )
    page.resize(1100, 900)
    page.show()
    QApplication.processEvents()
    try:
        text = page.detail_label.text()
        assert "4.7 GiB download" in text, text
        assert "20 GiB free needed" in text, text
        assert page.detail_label.isVisible()
    finally:
        page._timer.stop()
        page.deleteLater()


def _endfield_plan():
    raw = (FIXTURES / "endfield_get_latest.json").read_bytes()
    plan = endfield.resolve(lambda url, headers=None: raw)
    parts = json.loads(raw)["pkg"]["packs"]
    return plan, sum(int(p["package_size"]) for p in parts)


def _endfield(tmp_path):
    return direct_games.EndfieldBackend(
        make_context(tmp_path, "direct-endfield", {"prefix": str(tmp_path / "pfx")})
    )


def test_an_endfield_plan_says_its_update_is_the_whole_download():
    """Nadare cannot apply Endfield's delta yet (#1936): an update streams every part again."""
    plan, _ = _endfield_plan()

    assert plan.extra.get(sizes.FULL_UPDATE_KEY) is True


def test_an_endfield_update_shows_what_nadare_downloads(tmp_path, monkeypatch):
    """The figure is the parts Nadare streams, not the publisher's delta (patch.total_size),
    which would promise a 7 GB update and then download 66 GB."""
    plan, parts_total = _endfield_plan()
    backend = _endfield(tmp_path)
    _installed(backend, "0.0.1", "Endfield.exe")
    backend._load_manifest = lambda: plan
    backend.refresh_published_version()
    _offline(monkeypatch)

    status = backend.status()

    assert status.data["update_available"] is True
    assert status.data["update_download_bytes"] == parts_total
    # Streamed into place: there is no exact peak to quote, and no early refusal from it.
    assert "update_disk_bytes" not in status.data
    assert backend.update_space_needed() == 0


def test_a_fresh_endfield_install_has_no_update_line(tmp_path, monkeypatch):
    plan, parts_total = _endfield_plan()
    backend = _endfield(tmp_path)
    backend._load_manifest = lambda: plan
    backend.refresh_published_version()
    _offline(monkeypatch)

    status = backend.status()

    assert "update_download_bytes" not in status.data
    assert backend.published_install_sizes()[0] == parts_total


def test_a_plan_without_the_flag_still_shows_no_update_line(tmp_path, monkeypatch):
    """The flag, not the backend, makes a plan's total the update's size."""
    plan, _ = _endfield_plan()
    plan = dd.Plan(
        game_tag=plan.game_tag, version=plan.version, archives=plan.archives, exe=plan.exe
    )
    backend = _endfield(tmp_path)
    _installed(backend, "0.0.1", "Endfield.exe")
    backend._load_manifest = lambda: plan
    backend.refresh_published_version()
    _offline(monkeypatch)

    assert "update_download_bytes" not in backend.status().data
