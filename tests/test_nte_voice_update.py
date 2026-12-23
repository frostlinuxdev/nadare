# SPDX-License-Identifier: GPL-3.0-or-later
"""#2373: an NTE install without the chosen voice packs shows as an update.

The voice packs are part of the same game version, so the version check alone says
"up to date" and an install made before #2373 never got them. A finished sync now
records the voice choice in the version file (``nte_voice_packs``); a record without it
was made without the packs.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context

from nadare.backends.direct import NteDirectBackend
from nadare.core.gamefacts import primary_operation
from nadare.core.sources import nte


def _backend(tmp_path: Path, packs: str | None = None) -> NteDirectBackend:
    values = {"install_dir": str(tmp_path / "nte"), "prefix": str(tmp_path / "prefix")}
    if packs is not None:
        values["nte_voice_packs"] = packs
    return NteDirectBackend(make_context(tmp_path, "direct-nte", values))


def _install(backend: NteDirectBackend, recorded: str | None = None) -> None:
    game = backend.install_dir() / nte.EXE
    game.parent.mkdir(parents=True, exist_ok=True)
    game.write_bytes(b"MZ")
    backend._write_version_file("1.5.8", "nte")
    if recorded is not None:
        path = backend._version_path()
        data = json.loads(path.read_text())
        data["nte_voice_packs"] = recorded
        path.write_text(json.dumps(data))
    backend._write_latest("1.5.8")


@pytest.fixture(autouse=True)
def _own_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def test_an_install_from_before_the_packs_shows_an_update(tmp_path):
    backend = _backend(tmp_path)
    _install(backend)
    status = backend.status()
    assert status.data["update_available"] is True
    assert status.data["pending_voice_packs"] is True
    assert status.data["latest_version"] == "English and Japanese voice packs (about 4.1 GiB)"
    assert primary_operation(status) == "update"


@pytest.mark.parametrize("recorded", ["en+ja", "all"])
def test_an_install_with_the_chosen_pack_is_up_to_date(tmp_path, recorded):
    backend = _backend(tmp_path)
    _install(backend, recorded=recorded)
    status = backend.status()
    assert status.data["update_available"] is False
    assert "pending_voice_packs" not in status.data


def test_no_offer_when_the_player_chose_none(tmp_path):
    backend = _backend(tmp_path, "none")
    _install(backend)
    assert backend.status().data["update_available"] is False


def test_switching_language_offers_the_new_pack(tmp_path):
    backend = _backend(tmp_path, "en")
    _install(backend, recorded="en")
    assert backend.status().data["update_available"] is False
    backend.ctx.profile["nte_voice_packs"] = "ja"
    status = backend.status()
    assert status.data["update_available"] is True
    assert status.data["latest_version"].startswith("Japanese voice pack")
    backend.ctx.profile["nte_voice_packs"] = "all"
    assert backend.status().data["update_available"] is True


def test_english_and_japanese_is_the_default_and_the_plan_takes_both_tags(tmp_path):
    both = {"tags": ("pakchunk103", "pakchunk102")}
    assert _backend(tmp_path).plan_kwargs() == both
    assert _backend(tmp_path, "en+ja").plan_kwargs() == both
    assert _backend(tmp_path, "en").plan_kwargs() == {"tags": ("pakchunk103",)}
    assert _backend(tmp_path, "all").plan_kwargs() == {"tags": "all"}
    assert _backend(tmp_path, "none").plan_kwargs() == {"tags": "none"}
    assert _backend(tmp_path, "bogus").plan_kwargs() == both


def test_an_english_install_is_offered_only_the_japanese_pack(tmp_path):
    backend = _backend(tmp_path)
    _install(backend, recorded="en")
    status = backend.status()
    assert status.data["update_available"] is True
    assert status.data["latest_version"] == "Japanese voice pack (about 2 GiB)"


@pytest.mark.parametrize("chosen", ["en", "ja", "none"])
def test_both_packs_cover_either_single_language(tmp_path, chosen):
    backend = _backend(tmp_path, chosen)
    _install(backend, recorded="en+ja")
    assert backend.status().data["update_available"] is False


def test_the_settings_ask_for_the_language():
    option = next(o for o in NteDirectBackend.options if o.key == "nte_voice_packs")
    assert option.default == "en+ja"
    values = [value for _label, value in option.choices]
    assert values[0] == "en+ja" and {"en", "ja", "zh", "ko", "all", "none"} <= set(values)
    assert ("English and Japanese", "en+ja") in option.choices


def test_the_install_dialog_asks_for_the_edition():
    from nadare.core import backends as core_backends

    option, sizes = core_backends.install_choice("direct-nte")
    assert option.key == "nte_edition" and option.default == "uhd"
    assert 0 < sizes["hd"] < sizes["uhd"]


def test_a_real_version_update_keeps_its_own_label(tmp_path):
    backend = _backend(tmp_path)
    _install(backend)
    backend._write_latest("1.6.0")
    status = backend.status()
    assert status.data["update_available"] is True
    assert status.data["latest_version"] == "1.6.0"


@pytest.mark.parametrize("packs", ["en", "en+ja", "ko", "all", "none"])
def test_a_finished_sync_records_the_choice(tmp_path, packs):
    backend = _backend(tmp_path, packs)
    backend.install_dir().mkdir(parents=True)
    backend._record_synced_version(SimpleNamespace(version="1.5.8", game_tag="nte"))
    assert backend._read_version_file()["nte_voice_packs"] == packs


def test_missing_packs_never_block_a_shortcut_launch(tmp_path, monkeypatch):
    """#2282 stops a launch only for a newer game version; the packs can wait."""
    from nadare import launchnotice

    backend = _backend(tmp_path)
    _install(backend)
    monkeypatch.setattr(backend, "check_update", lambda *a, **k: None)
    assert backend.status().data["update_available"] is True
    assert launchnotice._direct_update_needed(backend, "nte") is None
    backend._write_latest("1.6.0")
    assert launchnotice._direct_update_needed(backend, "nte")


def test_the_page_names_the_packs_without_a_v(tmp_path):
    from nadare.gui.game_view import _version_text

    backend = _backend(tmp_path)
    _install(backend)
    label = backend.status().data["latest_version"]
    assert _version_text(label) == label
