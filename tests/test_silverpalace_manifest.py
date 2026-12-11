# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace's published file list (#1979).

An index node publishes the game's plain file list as ``silverpalace/silverpalace.json``
with its SHA-256 in ``silverpalace/index.json`` (the Stella Sora model). The client trusts
the list only through that hash, downloads only from the publisher's hosts, and checks each
file by size and MD5.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from nadare.core import directdl, hosting
from nadare.core.sources import silverpalace as sp

BASES = [
    "https://sppkgprod.silverpalacegame.com/",
    "https://sppkgob.elementagames.com/",
]


def manifest_doc(**over):
    doc = {
        "schema": 1,
        "game_tag": "silverpalace",
        "version": "1.0.0.0",
        "generated_at": "2026-12-11T12:00:00Z",
        "base_urls": list(BASES),
        "files": [
            {
                "path": "SilverPalaceClient.exe",
                "size": 3,
                "md5": hashlib.md5(b"exe").hexdigest(),
                "url": "cli/app/x/aa/base/SilverPalaceClient.exe",
            },
            {
                "path": "SilverPalace/Content/Paks/version.txt",
                "size": 16,
                "md5": "0" * 32,
                "url": "cli/app/x/bb/base/SilverPalace/Content/Paks/version.txt",
            },
        ],
    }
    doc.update(over)
    return doc


def publish(folder: Path, doc, *, sha=None, entry_over=None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(doc).encode()
    (folder / "silverpalace.json").write_bytes(raw)
    entry = {
        "version": doc.get("version") if isinstance(doc, dict) else "?",
        "url": "silverpalace.json",
        "sha256": sha if sha is not None else hashlib.sha256(raw).hexdigest(),
    }
    entry.update(entry_over or {})
    (folder / "index.json").write_text(json.dumps({"silverpalace": entry}))
    return folder / "index.json"


# ------------------------------------------------------------------------- loading
def test_the_index_entry_loads_the_list(tmp_path):
    manifest = sp.load_manifest(str(publish(tmp_path, manifest_doc())))
    assert manifest.version == "1.0.0.0"
    assert [f.path for f in manifest.files] == [
        "SilverPalaceClient.exe",
        "SilverPalace/Content/Paks/version.txt",
    ]
    assert manifest.base_urls == tuple(BASES)


@pytest.mark.parametrize("sha", ["", "nothex", "a" * 64])
def test_an_entry_without_the_right_sha256_is_refused(tmp_path, sha):
    with pytest.raises(sp.ManifestError, match="sha256"):
        sp.load_manifest(str(publish(tmp_path, manifest_doc(), sha=sha)))


def test_an_index_without_the_game_is_refused(tmp_path):
    (tmp_path / "index.json").write_text(json.dumps({"other": {"url": "x.json"}}))
    with pytest.raises(sp.ManifestError, match="no entry"):
        sp.load_manifest(str(tmp_path / "index.json"))


@pytest.mark.parametrize(
    "over, match",
    [
        ({"schema": 2}, "schema"),
        ({"schema": True}, "schema"),
        ({"game_tag": "other"}, "game_tag"),
        ({"version": ""}, "version"),
        ({"base_urls": []}, "base_urls"),
        ({"base_urls": ["http://sppkgob.elementagames.com/"]}, "https"),
        ({"base_urls": ["https://example.com/"]}, "host"),
        ({"base_urls": ["https://elementagames.com.example/"]}, "host"),
        ({"base_urls": ["https://user@sppkgob.elementagames.com/"]}, "https"),
        ({"files": {}}, "files"),
        ({"files": []}, "files"),
    ],
)
def test_a_bad_document_is_refused(tmp_path, over, match):
    with pytest.raises(sp.ManifestError, match=match):
        sp.load_manifest(str(publish(tmp_path, manifest_doc(**over))))


@pytest.mark.parametrize(
    "entry, match",
    [
        ({"path": "../evil.dll"}, "path"),
        ({"path": "/abs"}, "path"),
        ({"size": "3"}, "size"),
        ({"size": -1}, "size"),
        ({"size": True}, "size"),
        ({"md5": "xyz"}, "md5"),
        ({"url": "https://example.com/x"}, "url"),
        ({"url": "//example.com/x"}, "url"),
        ({"url": "cli/../../x"}, "url"),
        ({"url": ""}, "url"),
    ],
)
def test_a_bad_file_entry_is_refused(tmp_path, entry, match):
    doc = manifest_doc()
    doc["files"][0].update(entry)
    with pytest.raises(sp.ManifestError, match=match):
        sp.load_manifest(str(publish(tmp_path, doc)))


def test_a_path_listed_twice_is_refused(tmp_path):
    doc = manifest_doc()
    doc["files"][1]["path"] = "silverpalaceclient.EXE"
    with pytest.raises(sp.ManifestError, match="twice"):
        sp.load_manifest(str(publish(tmp_path, doc)))


# ------------------------------------------------------------------------- the plan
def test_the_plan_checks_every_file_and_names_the_other_hosts_as_mirrors(tmp_path):
    manifest = sp.load_manifest(str(publish(tmp_path, manifest_doc())))
    plan = sp.to_plan(manifest)
    assert isinstance(plan, directdl.Plan)
    assert plan.game_tag == "silverpalace" and plan.version == "1.0.0.0"
    assert plan.exe == "SilverPalaceClient.exe"
    first = plan.files[0]
    assert first.url == BASES[0] + "cli/app/x/aa/base/SilverPalaceClient.exe"
    assert first.mirrors == (BASES[1] + "cli/app/x/aa/base/SilverPalaceClient.exe",)
    assert first.size == 3 and first.md5 == hashlib.md5(b"exe").hexdigest()


def test_a_url_with_spaces_is_quoted(tmp_path):
    doc = manifest_doc()
    doc["files"][0]["url"] = "cli/app/x/aa/base/Silver Palace+1.exe"
    plan = sp.to_plan(sp.load_manifest(str(publish(tmp_path, doc))))
    assert plan.files[0].url == BASES[0] + "cli/app/x/aa/base/Silver%20Palace%2B1.exe"


def test_a_url_the_publisher_already_escaped_is_not_escaped_twice(tmp_path):
    """The publisher's list writes ``+`` as ``%2B`` (the CEF folder): quoting it again gave
    ``%252B`` and a 404 on all 70 of those files (#1979)."""
    doc = manifest_doc()
    doc["files"][0]["url"] = "cli/app/x/aa/base/CEF3/128.4.13%2Bg5%2Bchromium-128/libcef.dll"
    plan = sp.to_plan(sp.load_manifest(str(publish(tmp_path, doc))))
    expected = "cli/app/x/aa/base/CEF3/128.4.13%2Bg5%2Bchromium-128/libcef.dll"
    assert plan.files[0].url == BASES[0] + expected
    assert plan.files[0].mirrors == (BASES[1] + expected,)


def test_redirects_stay_on_the_publishers_hosts(tmp_path):
    plan = sp.to_plan(sp.load_manifest(str(publish(tmp_path, manifest_doc()))))
    allowed = plan.redirect_allowed
    assert allowed("https://cdn.silverpalacegame.com/x")
    assert allowed("https://sppkgob.elementagames.com/x")
    assert not allowed("https://example.com/x")
    assert not allowed("http://sppkgob.elementagames.com/x")


# ------------------------------------------------------------------------- where from
def test_the_list_comes_from_nadares_index_by_default(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)
    monkeypatch.setenv("NADARE_INDEX_BASE", "https://index.example/")
    assert hosting.silverpalace_index_url() == "https://index.example/silverpalace/index.json"
    assert sp.configured_manifest({}) == "https://index.example/silverpalace/index.json"


def test_the_index_off_means_no_list(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)
    monkeypatch.setenv("NADARE_INDEX_BASE", "")
    assert sp.configured_manifest({}) == ""


def test_the_environment_and_the_profile_can_name_another_list(monkeypatch):
    monkeypatch.setenv("NADARE_INDEX_BASE", "https://index.example/")
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)
    assert sp.configured_manifest({"manifest_index": "/tmp/i.json"}) == "/tmp/i.json"
    monkeypatch.setenv("SILVERPALACE_MANIFEST_INDEX", "/tmp/env.json")
    assert sp.configured_manifest({"manifest_index": "/tmp/i.json"}) == "/tmp/env.json"
