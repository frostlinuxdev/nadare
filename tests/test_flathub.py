# SPDX-License-Identifier: GPL-3.0-or-later
import json
from pathlib import Path

import pytest
import yaml

from nadare.core import backends, sandbox

ROOT = Path(__file__).resolve().parents[1]
FLATPAK = ROOT / "packaging/flatpak"


def test_manifest():
    manifest = next(FLATPAK.glob("*.yml")).read_text()
    # WoW64 needs 32-bit syscalls while the runtime stays 64-bit only (#2486).
    assert "--allow=multiarch" in yaml.safe_load(manifest)["finish-args"]
    for forbidden in ("i386", "GL32"):
        assert forbidden not in manifest
    pins = json.loads((FLATPAK / "proton-libs.json").read_text())
    assert {row["arch"] for row in pins} == {"amd64"}


def test_old_fgo():
    from nadare.gui.library_cards import backend_label

    assert backend_label("fgo-lepton") == "Unavailable"
    assert not backends.is_available("fgo-lepton")
    with pytest.raises(backends.BackendError, match="Fate/Grand Order is not available yet"):
        backends.get("fgo-lepton")


def test_fgo_catalog(qtbot):
    from nadare.core import storecatalog
    from nadare.gui.store import StoreCard

    (entry,) = storecatalog.entries(query="Fate/Grand Order")
    card = StoreCard(entry)
    qtbot.addWidget(card)
    assert not card.isEnabled()
    assert card.delivery_label.text() == "Not available yet"


def test_old_fgo_removal(qtbot, tmp_path):
    from nadare.core import removal
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    cfg = Config.load(tmp_path / "config.json")
    folder = tmp_path / "old"
    folder.mkdir()
    save = folder / "save"
    save.touch()
    cfg.add_profile("old", backend="fgo-lepton", prefix=str(folder))
    cfg.save()
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    window._mark_status_error("old", "unknown backend")
    status = window._snapshot("old")["status"]
    assert status.data.get("retired")
    assert "Fate/Grand Order is not available yet" in status.message
    result = removal.remove_game(cfg, "old", applications_dir=tmp_path, desktop_dir=tmp_path)
    assert not result.profile_kept and "old" not in cfg.profiles
    assert save.exists()


def test_flatpak_ignores_32bit_icds(monkeypatch):
    from nadare.core import graphics

    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    scanned = []

    def icds(path):
        scanned.append(path)
        return ["radeon_icd.i686.json"]

    monkeypatch.setattr("os.listdir", icds)
    assert not graphics._hardware_icd_present()
    assert not any("opengl-driver-32" in path for path in scanned)
