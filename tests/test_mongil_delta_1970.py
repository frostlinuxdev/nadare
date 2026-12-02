# SPDX-License-Identifier: GPL-3.0-or-later
"""Mongil: Star Dive updates from the publisher's per-build delta zips (#1970).

``builds?buildCode=A`` lists the full zip (1.11 GB) and, per starting build, a
``partialFileList`` entry with a smaller changed-files zip (from seq 61: 676 MB) plus the
paths that build dropped. The install records its ``buildSeq`` so the next update can use
the entry whose ``targetBuildSeq`` matches.
"""

from __future__ import annotations

import json
from pathlib import Path

from _backend_helpers import make_context

from nadare.backends.direct import MongilBackend
from nadare.core import directdl as dd
from nadare.core.sources import mongil

FIX = Path(__file__).parent / "fixtures" / "catalog" / "mongil_builds.json"
URL = "https://apis.netmarble.com/cpplauncher/api/game/monster2/builds?buildCode=A"


def payload(**changes) -> bytes:
    """The captured response, with ``changes`` applied to ``data``."""
    document = json.loads(FIX.read_text(encoding="utf-8"))
    document["data"].update(changes)
    return json.dumps(document).encode()


def document(data: dict) -> bytes:
    return json.dumps({"code": 0, "msg": "SUCCESS", "data": data}).encode()


def partial_document() -> dict:
    return json.loads(FIX.read_text(encoding="utf-8"))["data"]


class FakeFetch:
    def __init__(self, body: bytes):
        self.body = body
        self.calls: list[str] = []

    def __call__(self, url, headers=None):
        self.calls.append(url)
        assert url == URL
        return self.body


def _entry(data: dict, seq: int) -> dict:
    return next(e for e in data["partialFileList"] if e["targetBuildSeq"] == seq)


def test_the_delta_matching_the_installed_seq_is_the_partial_zip():
    data = partial_document()
    entry = _entry(data, 61)
    entry["deleteFilePaths"] = ["Old/obsolete.pak"]
    fetch = FakeFetch(json.dumps({"code": 0, "msg": "SUCCESS", "data": data}).encode())

    plan = mongil.resolve(fetch, installed_seq=61)

    (archive,) = plan.archives
    assert archive.source.url == entry["downloadUrl"]
    assert archive.source.md5.lower() == entry["fileHash"].lower()
    assert archive.source.size == entry["fileSizeByte"]
    assert archive.additive is True
    assert archive.stream is True
    assert archive.slot == "client"
    assert archive.installed_size == data["buildFullSizeByte"]
    assert plan.remove_paths == ("Old/obsolete.pak",)
    assert plan.extra["build_seq"] == data["buildSeq"]
    assert plan.version == data["buildVersion"]


def test_the_delta_plan_falls_back_to_the_full_zip():
    data = partial_document()
    plan = mongil.resolve(FakeFetch(payload()), installed_seq=61)

    full = plan.fallback
    assert full is not None
    (archive,) = full.archives
    assert archive.source.url == data["buildDownloadUrl"]
    assert archive.source.size == data["buildFileSizeByte"]
    assert archive.additive is False
    assert full.fallback is None
    assert full.remove_paths == ()


def test_the_full_size_byte_is_the_installed_size_hint():
    data = partial_document()
    plan = mongil.resolve(FakeFetch(payload()), installed_seq=61)
    size = dd.plan_size(plan)
    assert size.install == data["buildFullSizeByte"]
    assert size.download == _entry(data, 61)["fileSizeByte"]

    full = plan.fallback
    assert full.archives[0].installed_size == data["buildFullSizeByte"]
    assert dd.plan_size(full).install == data["buildFullSizeByte"]


def test_a_fresh_install_takes_the_full_zip():
    data = partial_document()
    plan = mongil.resolve(FakeFetch(payload()))
    (archive,) = plan.archives
    assert archive.source.url == data["buildDownloadUrl"]
    assert plan.fallback is None
    assert plan.remove_paths == ()
    assert plan.extra["build_seq"] == data["buildSeq"]


def test_an_installed_seq_without_an_entry_takes_the_full_zip():
    data = partial_document()
    plan = mongil.resolve(FakeFetch(payload()), installed_seq=999)
    (archive,) = plan.archives
    assert archive.source.url == data["buildDownloadUrl"]
    assert plan.fallback is None


def test_a_partial_entry_without_a_usable_hash_is_not_used():
    data = partial_document()
    del _entry(data, 61)["fileHash"]
    plan = mongil.resolve(FakeFetch(document(data)), installed_seq=61)
    (archive,) = plan.archives
    assert archive.source.url == data["buildDownloadUrl"]
    assert plan.fallback is None


def test_a_partial_entry_with_a_non_https_url_is_not_used():
    data = partial_document()
    _entry(data, 61)["downloadUrl"] = "http://monster2.example/delta.zip"
    plan = mongil.resolve(FakeFetch(document(data)), installed_seq=61)
    (archive,) = plan.archives
    assert archive.source.url == data["buildDownloadUrl"]


def test_the_top_level_delete_list_is_used_when_the_entry_has_none():
    data = partial_document()
    data["deleteFilePaths"] = ["Old/top-level.pak"]
    fetch = FakeFetch(json.dumps({"code": 0, "msg": "SUCCESS", "data": data}).encode())
    plan = mongil.resolve(fetch, installed_seq=61)
    assert plan.remove_paths == ("Old/top-level.pak",)


def test_unsafe_delete_paths_are_dropped():
    data = partial_document()
    data["deleteFilePaths"] = [
        "Old/ok.pak",
        "../outside.pak",
        "/etc/passwd",
        "back\\slash.pak",
        "",
        3,
    ]
    fetch = FakeFetch(json.dumps({"code": 0, "msg": "SUCCESS", "data": data}).encode())
    plan = mongil.resolve(fetch, installed_seq=61)
    assert plan.remove_paths == ("Old/ok.pak",)


def _backend(tmp_path):
    return MongilBackend(make_context(tmp_path, "direct-mongil"))


def test_the_install_records_its_build_seq(tmp_path):
    backend = _backend(tmp_path)
    data = partial_document()
    plan = mongil.resolve(FakeFetch(payload()), installed_seq=61)

    backend._record_synced_version(plan)

    record = backend._read_version_file()
    assert record is not None
    assert record["version"] == data["buildVersion"]
    assert record["build_seq"] == data["buildSeq"]
    assert backend.plan_kwargs() == {"installed_seq": data["buildSeq"]}


def test_a_record_without_a_build_seq_asks_for_the_full_zip(tmp_path):
    backend = _backend(tmp_path)
    backend._write_version_file("1.04.00", "mongil")
    record = backend._read_version_file()
    assert record is not None and "build_seq" not in record
    assert backend.plan_kwargs() == {}


def test_a_non_integer_build_seq_asks_for_the_full_zip(tmp_path):
    backend = _backend(tmp_path)
    backend._write_version_file("1.04.00", "mongil", extra={"build_seq": "64"})
    assert backend.plan_kwargs() == {}


def test_repair_always_asks_for_the_full_zip(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    backend._write_version_file("1.04.00", "mongil", extra={"build_seq": 64})
    backend.install_dir().mkdir(parents=True, exist_ok=True)
    forced: list[bool] = []
    monkeypatch.setattr(backend, "_sync_direct", lambda: forced.append(backend._force_full))
    monkeypatch.setattr(backend, "_missing_entries", lambda **kwargs: [])

    backend.repair()

    assert forced == [True]


def test_a_resumed_repair_asks_for_the_full_zip(tmp_path):
    backend = _backend(tmp_path)
    backend._write_version_file("1.04.00", "mongil", extra={"build_seq": 64})
    backend._write_install_marker(("1.04.00", "1.04.00"))
    assert backend.plan_kwargs() == {}


def test_a_resumed_update_keeps_its_delta(tmp_path):
    backend = _backend(tmp_path)
    backend._write_version_file("1.03.00", "mongil", extra={"build_seq": 55})
    backend._write_install_marker(("1.03.00", "1.04.00"))
    assert backend.plan_kwargs() == {"installed_seq": 55}


def test_a_response_without_a_build_seq_is_a_full_plan():
    data = partial_document()
    del data["buildSeq"]
    plan = mongil.resolve(FakeFetch(document(data)), installed_seq=61)
    assert plan.fallback is None
    assert "build_seq" not in plan.extra
