# SPDX-License-Identifier: GPL-3.0-or-later
"""An Azur Promilia install made by the official launcher shows its version (#2281 item 8).

The official launcher keeps ``game-launcher-config.json`` (with ``version``) in the game folder.
An imported install has no Nadare version record, so that file is the only local source.
An unknown or garbled file changes nothing: no version, as before.
"""

from __future__ import annotations

import json

import pytest

from nadare.backends import azurpromilia
from tests._backend_helpers import make_context

OFFICIAL = {
    "name": "AzurPromiliaJP.exe",
    "params": ["-start=azurpromilia_launcher"],
    "tag": "AZUPRO_JP",
    "version": "1.0.3",
}


@pytest.fixture
def backend(tmp_path):
    backend = azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))
    backend.install_dir().mkdir(parents=True)
    return backend


def _write(backend, data) -> None:
    text = data if isinstance(data, str) else json.dumps(data)
    (backend.install_dir() / "game-launcher-config.json").write_text(text, encoding="utf-8")


def test_an_official_install_shows_the_launchers_version(backend):
    _write(backend, OFFICIAL)
    assert backend._read_version_file() == {
        "version": "1.0.3",
        "game_tag": "AZUPRO_JP",
        "imported": True,
    }


def test_a_file_without_a_tag_is_still_read(backend):
    _write(backend, {k: v for k, v in OFFICIAL.items() if k != "tag"})
    assert backend._read_version_file()["version"] == "1.0.3"


def test_another_games_file_is_not_used(backend):
    _write(backend, {**OFFICIAL, "tag": "AZUPRO_EN"})
    assert backend._read_version_file() is None


def test_nadares_own_copy_of_the_file_is_not_an_official_install(backend):
    _write(backend, {**OFFICIAL, "written_by": "Nadare"})
    assert backend._read_version_file() is None


@pytest.mark.parametrize(
    "data",
    [
        "{not json",
        "[1, 2]",
        {**OFFICIAL, "version": 103},
        {**OFFICIAL, "version": ""},
        {**OFFICIAL, "version": "1.0.3; rm -rf"},
        {**OFFICIAL, "version": "../1.0"},
        b"\xff\xfe{",
    ],
)
def test_a_garbled_file_gives_no_version(backend, data):
    if isinstance(data, bytes):
        (backend.install_dir() / "game-launcher-config.json").write_bytes(data)
    else:
        _write(backend, data)
    assert backend._read_version_file() is None


def test_an_oversized_file_is_not_read(backend):
    # Valid JSON even when cut at the cap, so only the size check stops it.
    _write(backend, json.dumps(OFFICIAL) + " " * (70 * 1024))
    assert backend._read_version_file() is None


def test_a_link_is_not_followed(backend, tmp_path):
    outside = tmp_path / "elsewhere.json"
    outside.write_text(json.dumps(OFFICIAL))
    (backend.install_dir() / "game-launcher-config.json").symlink_to(outside)
    assert backend._read_version_file() is None


def test_nadares_own_record_still_wins(backend):
    _write(backend, OFFICIAL)
    (backend.install_dir() / ".nadare-version.json").write_text(
        '{"version": "1.0.2", "game_tag": "AZUPRO_JP"}'
    )
    record = backend._read_version_file()
    assert record["version"] == "1.0.2" and "imported" not in record


def test_no_file_gives_no_version(backend):
    assert backend._read_version_file() is None
