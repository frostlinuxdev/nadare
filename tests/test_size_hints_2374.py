# SPDX-License-Identifier: GPL-3.0-or-later
"""#2374: the download and install sizes shown before an install match what really happens.

Measured on 2026-12-12 from the publishers' live data:
- Aether Gazer 293: the update API sends 0 for both sizes; the zip is 8.89 GB and unpacks to
  10.40 GB (read from the zip's central directory). It unpacks while it downloads.
- Mongil 1.05.00: the zip Nadare installs is the game's 1.1 GB bootstrap (1.59 GB unpacked);
  the game fetches the rest of its data itself at first start, and Netmarble asks for 20 GB.
- Strinova, Reverse: 1999: archives that do not state their unpacked size, so the plan's
  install figure is the archive bytes (a floor) and the larger class hint was being ignored.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from _backend_helpers import make_context

from nadare.backends import direct, direct_games
from nadare.core import backends, diskspace
from nadare.core import directdl as dd
from nadare.core.sources import aethergazer

GB = 10**9


def _plan(*, files=(), archives=()):
    return dd.Plan(game_tag="t", version="1", files=files, archives=archives)


def _wuwa(tmp_path):
    return direct.WutheringWavesBackend(
        make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    )


def _archive(size, installed_size=0):
    return dd.Archive(
        name="game.7z",
        source=dd.RemoteFile("game.7z", "https://x/game.7z", size),
        unwrap=("7z",),
        installed_size=installed_size,
    )


# ---- archives that do not state their unpacked size -----------------------------------------
def test_an_archive_without_its_unpacked_size_installs_at_least_the_hint(tmp_path):
    backend = _wuwa(tmp_path)
    backend.install_size_hint = 8000
    backend._load_manifest = lambda: _plan(archives=(_archive(5000),))

    backend.refresh_published_version()

    assert backend.published_install_sizes() == (5000, 8000)


def test_an_archive_that_states_its_unpacked_size_keeps_it(tmp_path):
    backend = _wuwa(tmp_path)
    backend.install_size_hint = 8000
    backend._load_manifest = lambda: _plan(archives=(_archive(5000, installed_size=6000),))

    backend.refresh_published_version()

    assert backend.published_install_sizes() == (5000, 6000)


def test_a_floor_larger_than_the_hint_wins(tmp_path):
    backend = _wuwa(tmp_path)
    backend.install_size_hint = 4000  # the game grew since the hint was written
    backend._load_manifest = lambda: _plan(archives=(_archive(5000),))

    backend.refresh_published_version()

    assert backend.published_install_sizes() == (5000, 5000)


def test_plan_install_is_a_floor_only_for_archives_without_unpacked_size():
    loose = dd.RemoteFile("a.pak", "https://x/a.pak", 10)
    assert dd.plan_install_is_floor(_plan(files=(loose,))) is False
    assert dd.plan_install_is_floor(_plan(archives=(_archive(5, 9),))) is False
    assert dd.plan_install_is_floor(_plan(files=(loose,), archives=(_archive(5),))) is True


# ---- Aether Gazer ---------------------------------------------------------------------------
def _ag_fetch(zip_size, unzip_size):
    body = {
        "errorCode": 0,
        "data": {
            "gameUpdateInfo": {
                "currentVersion": "293",
                "zipFileSize": zip_size,
                "unzipFileSize": unzip_size,
                "downloadUrl": "https://cdn.example/293/pc/AG_293_B03AB844D2F9C0359577D7200D0FB67E.zip",
                "fileName": "AG_293_B03AB844D2F9C0359577D7200D0FB67E.zip",
            }
        },
    }
    return lambda url, headers=None: json.dumps(body).encode()


def test_aether_gazer_reads_the_sizes_when_the_publisher_fills_them():
    plan = aethergazer.resolve(_ag_fetch(8_888_424_428, 10_399_015_375))

    assert dd.plan_size(plan) == dd.PlanSize(download=8_888_424_428, install=10_399_015_375)


def test_aether_gazer_zero_sizes_mean_not_stated():
    # What the API sends today: both 0. Unknown, not an empty game.
    plan = aethergazer.resolve(_ag_fetch(0, 0))

    archive = plan.archives[0]
    assert archive.source.size is None
    assert archive.installed_size == 0  # the dataclass's "not stated"


def test_aether_gazer_hints_are_the_measured_sizes():
    cls = direct_games.AetherGazerBackend
    assert cls.download_size_hint == int(8.9 * GB)
    assert cls.install_size_hint == int(10.4 * GB)
    assert backends.download_size_hint("direct-aethergazer") == int(8.9 * GB)
    # Streamed: it unpacks while it downloads, so the finished size is the peak.
    assert backends.install_space_hint("direct-aethergazer") == int(10.4 * GB)


# ---- Mongil ---------------------------------------------------------------------------------
def test_mongil_needs_the_space_the_whole_game_takes():
    cls = direct_games.MongilBackend
    assert cls.install_size_hint == 20 * GB
    assert cls.install_space_hint == 20 * GB
    assert "downloads most of its data" in cls.page_summary
    assert "20 GB" in cls.page_summary


def test_mongil_install_check_keeps_20_gb_over_the_bootstrap(tmp_path, monkeypatch):
    backend = SimpleNamespace(
        kind="direct-mongil",
        install_dir=lambda: tmp_path,
        install_space_hint=20 * GB,
        install_size_hint=20 * GB,
        published_install_sizes=lambda: (1_109_322_398, 1_585_988_982),
    )
    monkeypatch.setattr(diskspace.storage, "guard_install", lambda b: None)
    from nadare.core import execmount

    monkeypatch.setattr(execmount, "guard_install", lambda b: None)
    checked = []
    monkeypatch.setattr(
        diskspace, "check_space", lambda path, needed, margin=0.0: checked.append(int(needed))
    )
    monkeypatch.setattr(diskspace, "tree_bytes", lambda path, **kw: 0)

    size, _path = diskspace.install_space(backend)

    assert size == 20 * GB
    assert checked == [20 * GB]


def test_the_install_sheet_keeps_a_declared_peak_over_the_cached_plan(tmp_path, monkeypatch):
    """Download: what the plan fetches. Free space: the backend's declared peak when larger."""
    from PyQt6.QtWidgets import QApplication, QDialog, QLabel

    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow
    from nadare.gui.quick_install import QuickInstallDialog

    QApplication.instance() or QApplication([])
    monkeypatch.delenv("NADARE_ASSUME_NOTICES", raising=False)
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("mongil", backend="direct-mongil", title="Mongil")
    window = MainWindow(cfg)
    monkeypatch.setattr(window, "_snapshot", lambda profile: {})
    monkeypatch.setattr(window, "_needs_notice", lambda profile: False)
    monkeypatch.setattr(
        backends,
        "create",
        lambda profile, config: SimpleNamespace(
            install_dir=lambda: tmp_path,
            published_install_sizes=lambda: (2 * GB, 3 * GB),
        ),
    )
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (20 * GB, tmp_path))
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 100 * GB)
    shown = []

    def capture(dialog):
        shown.append(dialog)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QuickInstallDialog, "exec", capture)
    try:
        assert window._confirm_download("mongil") is True
        text = "\n".join(label.text() for label in shown[0].findChildren(QLabel))
        assert "about 1.9 GiB" in text, text
        assert "Keep about 20 GiB free" in text, text  # 20 GB plus the margin
    finally:
        window.close()
