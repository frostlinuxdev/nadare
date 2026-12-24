# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2059 review findings: the Language row's edge cases and KiboTL's retirement."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_azur_translations_2054 import (
    BOOT,
    CPDD,
    POOL,
    TORI,
    Game,
    HeadlessBackend,
    _actions,
    _fakes,
    _sha,
)

from nadare.core import externalops, patches, patchops, patchspecs
from nadare.core import externalpatch as ep
from nadare.core.backends import BackendError
from nadare.core.events import Event


@pytest.fixture
def tori(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(externalops.paths, "cache_dir", lambda: tmp_path / "cache")
    root = tmp_path / "game"
    root.mkdir()
    (root / ".nadare-version.json").write_text('{"version": "1.0.2"}')
    return HeadlessBackend(root, Game(root))


def _cpdd_record(root: Path, rel: str = POOL, data: bytes = b"cpdd") -> None:
    ep.save_record(
        root, ep.ExternalRecord(CPDD.id, "patcher-v1", "ab" * 32, None, {rel: _sha(data)})
    )


# ---------------------------------------------------------------- 1: a part-way install


def test_a_part_way_install_shows_as_partial_and_can_be_applied_again(tori, tmp_path):
    real = tori.game.__call__

    def half(args):
        if "install" in args:
            (tori.root / POOL).write_bytes(b"en")
            return 1, "patch 1.7.7\nerror: Windows refused to write boot.r."
        return real(args)

    tori.game = half
    with pytest.raises(BackendError, match="refused to write"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert externalops.status(tori, TORI.id) == "partial"  # not "applied": boot.r is Japanese
    tori.game = real
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert externalops.status(tori, TORI.id) == "applied"


def test_an_install_that_reports_mixed_is_partial(tori, tmp_path):
    real = tori.game.__call__

    def mixed(args):
        if "install" in args:
            (tori.root / POOL).write_bytes(b"en")
            return 0, "patch 1.7.7\nstatus: mixed: one file failed"
        return real(args)

    tori.game = mixed
    with pytest.raises(BackendError, match="not fully on"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert externalops.status(tori, TORI.id) == "partial"


# ---------------------------------------------------------------- 2: a record a game update undid


def test_restoring_japanese_over_an_undone_record_just_forgets_it(tori, tmp_path):
    _cpdd_record(tori.root)  # CPDD's file no longer has CPDD's bytes: undone
    assert externalops.status(tori, CPDD.id) == "undone"
    externalops.restore(tori, CPDD.id, **_fakes(tmp_path))  # windowed, but nothing to undo
    assert ep.load_record(tori.root, CPDD.id) is None
    assert tori.ran == []


def test_a_successful_run_drops_another_tools_undone_record(tori, tmp_path):
    _cpdd_record(tori.root)
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert ep.load_record(tori.root, CPDD.id) is None
    externalops.restore(tori, TORI.id, **_fakes(tmp_path))
    # Japanese chosen: no old "the update undid CPDD" line comes back.
    assert [externalops.status(tori, t.id) for t in (CPDD, TORI)] == ["none", "none"]


# ---------------------------------------------------------------- 3: applied outside Nadare


def test_english_put_in_outside_nadare_is_taken_over_so_it_can_be_undone(tori, tmp_path):
    for rel in (POOL, BOOT):
        (tori.root / rel).write_bytes(b"en")
    record = externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert _actions(tori) == ["status", "restore", "install"]
    assert record is not None and sorted(record.files) == sorted([POOL, BOOT])
    assert externalops.status(tori, TORI.id) == "applied"


def test_the_headless_run_ends_with_a_plain_done_line(tori, tmp_path):
    events: list[Event] = []
    tori.ctx.emit = events.append
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    done = [e.message for e in events if e.kind == "done"]
    assert done and "torikushiii" in done[-1] and "Press Play" in done[-1]


# ---------------------------------------------------------------- 4: KiboTL stays retired


def test_updating_a_retired_overlay_is_refused(tmp_path, monkeypatch):
    class B:
        kind = TORI.kind

        def install_dir(self):
            return tmp_path

    monkeypatch.setattr(patchspecs, "refresh", lambda kind: (patchspecs.KIBOTL_EN,))
    monkeypatch.setattr(patches, "recover", lambda root: None)
    with pytest.raises(BackendError, match="no longer"):
        patchops.update(B(), patchspecs.KIBOTL_EN.id)


def test_an_update_that_undid_kibotl_does_not_say_apply_it_again(tmp_path, monkeypatch):
    said: list[str] = []

    class B:
        kind = TORI.kind

        def install_dir(self):
            return tmp_path

        def info(self, text):
            said.append(text)

    monkeypatch.setattr(patchops, "offered", lambda backend: (patchspecs.KIBOTL_EN,))
    monkeypatch.setattr(patches, "stale", lambda root, specs: [patchspecs.KIBOTL_EN])
    assert patchops.warn_if_undone(B()) is True
    assert said and "Apply it again" not in said[0] and "Language" in said[0]


# ---------------------------------------------------------------- 5: when KiboTL comes out


def _overlays(monkeypatch, ids: tuple[str, ...]) -> list:
    records = [SimpleNamespace(id=i) for i in ids]
    reverts: list = []
    monkeypatch.setattr(patches, "applied_patches", lambda root: tuple(records))
    monkeypatch.setattr(patches, "in_place", lambda root, record: True)
    monkeypatch.setattr(patches, "recover", lambda root: None)
    monkeypatch.setattr(
        patches, "revert", lambda root, pid, *, keep_backups=True: reverts.append(pid)
    )
    return reverts


def test_kibotl_stays_when_the_patcher_cannot_start(tori, tmp_path, monkeypatch):
    reverts = _overlays(monkeypatch, ("kibotl-en",))
    monkeypatch.delenv("DISPLAY", raising=False)
    with pytest.raises(BackendError, match="desktop session"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert reverts == []


def test_kibotl_stays_when_the_patcher_cannot_be_fetched(tori, tmp_path, monkeypatch):
    reverts = _overlays(monkeypatch, ("kibotl-en",))

    def offline(tool):
        raise ep.ReleaseLookupError("GitHub cannot be reached")

    for tool in (CPDD, TORI):
        with pytest.raises(BackendError):
            externalops.run(tori, tool.id, consent=True, fetch_release=offline)
    assert reverts == []


def test_kibotl_comes_out_once_the_patcher_is_in_hand(tori, tmp_path, monkeypatch):
    reverts = _overlays(monkeypatch, ("kibotl-en",))
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert reverts == ["kibotl-en"]


def test_an_overlay_that_is_still_offered_is_not_removed_unasked(tori, tmp_path, monkeypatch):
    reverts = _overlays(monkeypatch, ("some-other-overlay",))
    with pytest.raises(BackendError, match="some-other-overlay"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert reverts == [] and "install" not in _actions(tori)


# ---------------------------------------------------------------- 7: the CLI without --id


def _cli(action: str, backend) -> tuple[int, list[str]]:
    from nadare import external_cli

    printed: list[str] = []
    args = argparse.Namespace(action=action, id=None, yes=False)
    code = external_cli.run(args, backend, "azur", lambda e: printed.append(e.message))
    return code, printed


def test_cli_restore_without_an_id_undoes_the_tool_in_the_game(tori, tmp_path, monkeypatch):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    monkeypatch.setattr(externalops, "offered", lambda backend: (CPDD, TORI))
    fakes = _fakes(tmp_path)
    real = externalops.restore
    monkeypatch.setattr(externalops, "restore", lambda b, tid, **k: real(b, tid, **{**fakes, **k}))
    code, printed = _cli("external-restore", tori)
    assert code == 0 and externalops.status(tori, TORI.id) == "none"


def test_cli_status_without_an_id_lists_every_tool(tori, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(externalops, "offered", lambda backend: (CPDD, TORI))
    code, _ = _cli("external-status", tori)
    out = capsys.readouterr().out
    assert code == 0 and "cpdd-en" in out and "torikushiii-en" in out


# ---------------------------------------------------------------- 8: what the tests missed


def test_restore_uses_the_cached_patcher_that_made_the_record(tori, tmp_path):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    record = ep.load_record(tori.root, TORI.id)
    cached = tmp_path / "cache" / "external" / TORI.id / record.tag / TORI.exe_asset
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"MZ")
    assert ep.sha256_file(cached) == record.exe_sha256

    def no_lookup(tool):
        raise AssertionError("restore looked up a release although the copy is cached")

    tori.ran.clear()
    externalops.restore(tori, TORI.id, fetch_release=no_lookup)
    assert tori.ran[0][0] == str(cached)


def test_an_install_keeps_the_copy_that_made_the_record(tori, tmp_path, monkeypatch):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    old = ep.load_record(tori.root, TORI.id)
    (tori.root / BOOT).write_bytes(b"jp")
    kept: list = []
    real = externalops._get_exe
    monkeypatch.setattr(
        externalops,
        "_get_exe",
        lambda *a, keep=(), **k: kept.append(keep) or real(*a, keep=keep, **k),
    )
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert kept and old.tag in kept[0]


def test_the_unpacked_patcher_is_noted_for_offline_use(tmp_path):
    from test_azur_translations_2054 import _fetch, _zip

    exe, _ = _fetch(tmp_path, _zip({"AP-English-Patcher.exe": b"MZ tool"}))
    note = exe.with_name(exe.name + ".sha256")
    assert note.read_text().strip() == ep.sha256_file(exe)
    assert ep.cached_exe(TORI, tmp_path / "cache") == ("v1.7.7", exe)


def test_cli_restore_without_an_id_or_a_record_takes_the_headless_tool(tori, monkeypatch):
    monkeypatch.setattr(externalops, "offered", lambda backend: (CPDD, TORI))
    from nadare import external_cli

    assert external_cli._holder(tori, (CPDD, TORI)) is TORI
