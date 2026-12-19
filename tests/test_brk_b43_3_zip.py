# SPDX-License-Identifier: GPL-3.0-or-later
import random
import zipfile

import pytest

from nadare.core import gamelogs, logview


def test_large_game_attachments(tmp_path, monkeypatch):
    logs = []
    for i in range(7):
        path = tmp_path / f"雪'{i}.log"
        path.write_text(random.Random(i).randbytes(1000000).hex() + "latest")
        logs.append(gamelogs.GameLog(path, path.name, i))
    monkeypatch.setattr(gamelogs, "find", lambda *_: logs)
    dest = tmp_path / "bundle.zip"
    logview.diagnostic_bundle(
        ["nte"], tmp_path, dest, redact=False, game_folders={"nte": (tmp_path, None)}
    )
    assert dest.stat().st_size <= 8 * 1024**2
    with zipfile.ZipFile(dest) as z:
        assert b"omitted" in z.read("README.txt")
        assert z.read("raw/nte/game/雪'6.log").endswith(b"latest")


def test_large_report(tmp_path):
    dest = tmp_path / "bundle.zip"
    logview.diagnostic_bundle(
        [],
        tmp_path,
        dest,
        max_zip_bytes=4096,
        redact=False,
        report_text=random.Random(1).randbytes(10000).hex() + "last",
    )
    assert dest.stat().st_size <= 4096
    with zipfile.ZipFile(dest) as z:
        assert b"shortened" in z.read("README.txt")
        assert z.read("report.txt").endswith(b"last")


def test_impossible_cap_preserves_destination(tmp_path):
    dest = tmp_path / "bundle.zip"
    dest.write_bytes(b"old")
    with pytest.raises(ValueError):
        logview.diagnostic_bundle([], tmp_path, dest, max_zip_bytes=1)
    assert dest.read_bytes() == b"old"


def test_report_names_cuts(tmp_path):
    dest = tmp_path / "report.zip"
    logview.diagnostic_bundle(
        [],
        tmp_path,
        dest,
        max_zip_bytes=4096,
        redact=False,
        report_text=random.Random(2).randbytes(10000).hex(),
    )
    with zipfile.ZipFile(dest) as z:
        assert b"report.txt" in z.read("report.txt")


def test_caller_cannot_raise_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(logview, "DIAGNOSTIC_ZIP_CAP_BYTES", 4096)
    dest = tmp_path / "report.zip"
    logview.diagnostic_bundle(
        [],
        tmp_path,
        dest,
        max_zip_bytes=65536,
        redact=False,
        report_text=random.Random(3).randbytes(10000).hex(),
    )
    assert dest.stat().st_size <= 4096
