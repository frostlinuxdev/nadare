# SPDX-License-Identifier: GPL-3.0-or-later
"""#1967: an install size comes from the resolved plan where the source has one.

The class hints are the offline fallback and had gone stale; the background update check
already resolves the plan, so it now caches what that plan weighs, and the install check and
the install sheet use that figure.
"""

from __future__ import annotations

import json
from pathlib import Path

from _backend_helpers import make_context

from nadare.backends import direct, direct_games, direct_tof, nte_voices
from nadare.core import directdl as dd
from nadare.core import diskspace
from nadare.core.sources import bd2, hoyo

GB = 10**9
GIB = 2**30
FIXTURES = Path(__file__).parent / "fixtures" / "catalog"


def _plan(*, files=(), archives=(), sophon=()):
    return dd.Plan(game_tag="t", version="1", files=files, archives=archives, sophon=sophon)


def test_a_plan_says_what_it_downloads_and_what_it_installs():
    packed = dd.RemoteFile("a.pak", "https://x/a.pak", 100, packed=dd.Packed(size=40))
    plain = dd.RemoteFile("b.pak", "https://x/b.pak", 60)
    archive = dd.Archive(
        name="c.zip",
        source=dd.RemoteFile("c.zip", "https://x/c.zip", 30),
        installed_size=500,
    )
    package = dd.sophon.SophonPackage(
        "g-1", "https://x/m", "https://x/c", "m", 1000, compressed_size=300
    )

    size = dd.plan_size(_plan(files=(packed, plain), archives=(archive,), sophon=(package,)))

    assert size.download == 40 + 60 + 30 + 300
    assert size.install == 100 + 60 + 500 + 1000


class _Fetch:
    def __init__(self, routes):
        self.routes = routes

    def __call__(self, url, headers=None):
        if url not in self.routes:
            raise AssertionError(f"unexpected fetch: {url}")
        return self.routes[url]


def _hi3_fetch():
    branches = json.loads((FIXTURES / "hoyo_getGameBranches_hi3.json").read_text())
    build = json.loads((FIXTURES / "hoyo_getBuild_hi3.json").read_text())
    main = branches["data"]["game_branches"][0]["main"]
    branches_url = (
        "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
        "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=5TIVvvcwtM"
    )
    build_url = (
        "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild?"
        f"branch=main&package_id={main['package_id']}&password={main['password']}"
    )
    return _Fetch(
        {
            branches_url: json.dumps(branches).encode(),
            build_url: json.dumps(build).encode(),
        }
    ), build


def test_a_sophon_game_weighs_its_packages_both_ways():
    fetch, build = _hi3_fetch()
    plan = hoyo.resolve("bh3_global", fetch)

    size = dd.plan_size(plan)

    manifests = build["data"]["manifests"]
    assert size.download == sum(int(m["stats"]["compressed_size"]) for m in manifests)
    assert size.install == sum(int(m["stats"]["uncompressed_size"]) for m in manifests)


def test_bd2_reports_the_unpacked_size_its_api_gives():
    game = json.loads((FIXTURES / "bd2_game.json").read_text())
    plan = bd2.resolve(lambda url, headers=None: (FIXTURES / "bd2_game.json").read_bytes())

    size = dd.plan_size(plan)

    assert size.install == int(game["last_file"]["unziped_size"])


def test_the_hints_are_the_publishers_current_numbers():
    assert direct.WutheringWavesBackend.install_size_hint == int(94.6 * GIB)
    assert direct.WutheringWavesBackend.install_choice_sizes == {
        "sd": int(68.5 * GIB),
        "hd": int(94.6 * GIB),
        "uhd": int(117.0 * GIB),
    }
    assert direct.GenshinBackend.install_size_hint == int(162.3 * GB)
    assert direct.StarRailBackend.install_size_hint == int(121.3 * GB)
    assert direct.ZenlessBackend.install_size_hint == int(93.7 * GB)
    assert direct_games.SnowbreakBackend.install_size_hint == int(56.2 * GB)
    assert direct_games.EndfieldBackend.download_size_hint == int(66.8 * GB)
    assert direct_tof.TofBackend.install_size_hint == int(131.0 * GB)
    assert direct.BrownDust2Backend.install_size_hint == int(0.86 * GB)


def test_ntes_figure_counts_the_voices_a_normal_install_downloads():
    """#2699: the store and the confirm window left the two default packs out."""
    nte = direct_games.NteDirectBackend

    assert nte.install_size_hint == nte.install_choice_sizes[nte_voices.DEFAULT]
    assert nte.install_choice_sizes["none"] == int(86.3 * GB)


def test_the_wuwa_quality_text_names_the_sizes_the_option_holds():
    option = next(
        o for o in direct.WutheringWavesBackend.options if o.key == "wuwa_quality"
    )
    text = option.help or ""

    assert "SD about 68 GiB" in text
    assert "HD about 95 GiB" in text
    assert "UHD about 117 GiB" in text


def _wuwa(tmp_path):
    return direct.WutheringWavesBackend(
        make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    )


def test_the_background_check_caches_what_the_plan_weighs(tmp_path):
    backend = _wuwa(tmp_path)
    plan = _plan(files=(dd.RemoteFile("a.pak", "https://x/a.pak", 7000),))
    backend._load_manifest = lambda: plan

    backend.refresh_published_version()

    assert backend.published_install_sizes() == (7000, 7000)


def test_the_install_check_uses_the_cached_plan_size_before_the_hint(tmp_path, monkeypatch):
    backend = _wuwa(tmp_path)
    backend._load_manifest = lambda: _plan(
        files=(dd.RemoteFile("a.pak", "https://x/a.pak", 5000),)
    )
    backend.refresh_published_version()
    checked = []
    monkeypatch.setattr(
        diskspace, "check_space", lambda path, needed, margin=0.0: checked.append(int(needed))
    )
    monkeypatch.setattr(diskspace, "tree_bytes", lambda path, **kw: 0)

    size, _path = diskspace.install_space(backend)

    assert size == 5000
    assert checked == [5000]


def test_the_reservation_promises_the_cached_plan_size(tmp_path, monkeypatch):
    from nadare.core import operation_policy

    backend = _wuwa(tmp_path)
    backend.install_size_hint = 1000  # the offline constant must lose to the plan
    backend._load_manifest = lambda: _plan(
        files=(dd.RemoteFile("a.pak", "https://x/a.pak", 5000),)
    )
    backend.refresh_published_version()
    reserved = []
    monkeypatch.setattr(
        diskspace,
        "reserve",
        lambda path, needed, owner=None: reserved.append(int(needed)),
    )
    monkeypatch.setattr(diskspace, "tree_bytes", lambda path, **kw: 0)

    operation_policy.reserve_install_space(backend, "wuwa")

    assert reserved == [5000]


def test_the_install_sheet_shows_the_cached_plan_size(tmp_path, monkeypatch):
    """The click-before sheet names what the resolved plan downloads and needs free."""
    from types import SimpleNamespace

    from PyQt6.QtWidgets import QApplication, QDialog, QLabel

    from nadare.core import backends
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow
    from nadare.gui.quick_install import QuickInstallDialog

    QApplication.instance() or QApplication([])
    monkeypatch.delenv("NADARE_ASSUME_NOTICES", raising=False)
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("wuwa", backend="direct-wuwa", title="Wuthering Waves")
    window = MainWindow(cfg)
    monkeypatch.setattr(window, "_snapshot", lambda profile: {})
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 900 * GB)
    monkeypatch.setattr(
        backends,
        "create",
        lambda profile, config: SimpleNamespace(
            install_dir=lambda: tmp_path,
            published_install_sizes=lambda: (7 * GB, 9 * GB),
        ),
    )
    monkeypatch.setattr(backends, "install_space_hint", lambda kind: None)
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (9 * GB, tmp_path))
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 100 * GB)
    shown = []

    def capture(dialog):
        shown.append(dialog)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QuickInstallDialog, "exec", capture)
    try:
        assert window._confirm_download("wuwa") is True
        text = "\n".join(label.text() for label in shown[0].findChildren(QLabel))
        assert "about 6.5 GiB" in text, text
        assert "Keep about 8.8 GiB free" in text, text
    finally:
        window.close()
