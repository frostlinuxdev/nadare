# SPDX-License-Identifier: GPL-3.0-or-later
"""The records of a translation tool and of a Steam change are not lost by the next save."""

from __future__ import annotations

import errno

import pytest

from nadare.core import atomicfile, externalpatch, safetycheck, steamundo

H = "a" * 64


def _record(tool_id: str, files: int = 1) -> externalpatch.ExternalRecord:
    names = [f"AzurPromiliaJP_Data/.res/some/longer/folder/name/{i:06d}.bin" for i in range(files)]
    return externalpatch.ExternalRecord(
        tool_id=tool_id,
        tag="v1",
        exe_sha256=H,
        game_build=None,
        files=dict.fromkeys(names, H),
        marker_sha256=H,
        stamps={name: (1, 2, H) for name in names},
    )


def test_a_record_of_many_files_is_read_back_whole(tmp_path):
    externalpatch.save_record(tmp_path, _record("cpdd-en", files=8000))
    assert externalpatch._state_path(tmp_path).stat().st_size > 1024 * 1024
    record = externalpatch.load_record(tmp_path, "cpdd-en")
    assert record is not None and len(record.files) == 8000


@pytest.mark.parametrize("damage", [b"{ not json", b"[]", b"\xff\xfe", b""])
def test_a_damaged_tool_record_is_kept_aside_by_the_next_save(tmp_path, damage):
    path = externalpatch._state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(damage)
    externalpatch.save_record(tmp_path, _record("cpdd-en"))
    assert externalpatch.load_record(tmp_path, "cpdd-en") is not None
    aside = list(path.parent.glob(f"{path.name}.corrupt-*"))
    assert [p.read_bytes() for p in aside] == [damage]


def test_a_tool_record_that_cannot_be_read_now_is_not_replaced(tmp_path, monkeypatch):
    externalpatch.save_record(tmp_path, _record("torikushiii-en"))
    path = externalpatch._state_path(tmp_path)
    before = path.read_bytes()

    def broken(*args, **kwargs):
        raise OSError(errno.EIO, "read error")

    with monkeypatch.context() as m:
        m.setattr(atomicfile, "read_regular_text", broken)
        with pytest.raises(OSError):
            externalpatch.save_record(tmp_path, _record("cpdd-en"))
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", [b"{ not json", b"[]", b"\xff\xfe"])
def test_a_damaged_steam_undo_file_is_kept_aside_by_the_next_save(tmp_path, damage):
    path = tmp_path / steamundo.FILE
    path.write_bytes(damage)
    steamundo.save("1", "set_runner", None, where="x", state_dir=tmp_path)
    assert steamundo.load("1", state_dir=tmp_path) == ("set_runner", None)
    assert [p.read_bytes() for p in tmp_path.glob(f"{steamundo.FILE}.corrupt-*")] == [damage]


def test_a_steam_undo_file_that_cannot_be_read_now_is_not_replaced(tmp_path, monkeypatch):
    steamundo.save("1", "set_runner", None, where="x", state_dir=tmp_path)
    path = tmp_path / steamundo.FILE
    before = path.read_bytes()

    def broken(*args, **kwargs):
        raise OSError(errno.EIO, "read error")

    with monkeypatch.context() as m:
        m.setattr(steamundo.Path, "read_text", broken)
        with pytest.raises(OSError):
            steamundo.save("2", "set_runner", None, where="x", state_dir=tmp_path)
        assert steamundo.load("1", state_dir=tmp_path) is None  # reading alone never raises
    assert path.read_bytes() == before


def _warning() -> safetycheck.SafetyResult:
    return safetycheck.SafetyResult(
        level=safetycheck.COMPROMISED, checked_at="2026-12-22T00:00:00+00:00"
    )


@pytest.mark.parametrize("action", ["save", "dismiss"])
def test_a_safety_result_that_cannot_be_read_now_is_not_replaced(tmp_path, monkeypatch, action):
    path = tmp_path / "safety.json"
    safetycheck.save_result("one", _warning(), path=path)
    before = path.read_bytes()

    def broken(*args, **kwargs):
        raise OSError(errno.EIO, "read error")

    with monkeypatch.context() as m:
        m.setattr(safetycheck.Path, "read_bytes", broken)
        with pytest.raises(OSError):
            if action == "save":
                safetycheck.save_result("two", _warning(), path=path)
            else:
                safetycheck.dismiss("two", path=path)
        assert safetycheck.load_all_results(path=path) == {}  # reading alone never raises
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", [b"{ not json", b"[]", b"\xff\xfe"])
def test_damaged_safety_results_are_kept_aside_by_the_next_save(tmp_path, damage):
    path = tmp_path / "safety.json"
    path.write_bytes(damage)
    safetycheck.save_result("one", _warning(), path=path)
    assert safetycheck.load_result("one", path=path).level == safetycheck.COMPROMISED
    assert [p.read_bytes() for p in tmp_path.glob("safety.json.corrupt-*")] == [damage]
