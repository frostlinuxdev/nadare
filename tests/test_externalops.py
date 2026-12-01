# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Running an external patch tool for a game backend (CPDD)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from nadare.core import externalops, externalpatch
from nadare.core.backends import BackendError

TOOL = externalpatch.CPDD_EN
REL = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"


class FakeCtx:
    cancel = None

    def __init__(self) -> None:
        self.events: list = []

    def emit(self, event) -> None:
        self.events.append(event)


class FakeBackend:
    kind = TOOL.kind

    def __init__(self, root: Path, *, edits: bool = True) -> None:
        self.root = root
        self.ctx = FakeCtx()
        self.edits = edits
        self.ran: list[list[str]] = []
        self.said: list[str] = []

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.said.append(text)

    def run_in_prefix(self, args: list[str], cwd: Path) -> int:
        self.ran.append(args)
        self.cwd = cwd
        link = self.prefix() / TOOL.prefix_path
        self.saw_game_at_prefix_path = link.is_dir() and link.resolve() == self.root.resolve()
        self.saw_launcher_config = (self.root / "game-launcher-config.json").is_file()
        if self.edits:
            (self.root / REL).write_bytes(b"english patched")
        return 0


@pytest.fixture
def backend(tmp_path):
    root = tmp_path / "game"
    d = root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles"
    d.mkdir(parents=True)
    (d / "a.r").write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2", "game_tag": "AZUPRO_JP"}')
    return FakeBackend(root)


def _fakes(tmp_path):
    exe_bytes = b"MZ"
    exe = tmp_path / "cache" / "AzurPromiliaEnglish.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(exe_bytes)
    release = externalpatch.Release(tag="patcher-v0.6.18", exe_url="https://github.com/a", sums_url="https://github.com/b")
    return release, exe, hashlib.sha256(exe_bytes).hexdigest()


def test_offered_only_for_the_games_kind(backend):
    assert externalops.offered(backend) == (TOOL, externalpatch.TORIKUSHIII_EN)

    class Other(FakeBackend):
        kind = "something-else"

    assert externalops.offered(Other(backend.root)) == ()


def test_run_requires_consent_and_touches_nothing(backend, tmp_path):
    release, exe, _ = _fakes(tmp_path)
    with pytest.raises(BackendError, match="accept"):
        externalops.run(backend, TOOL.id, consent=False,
                        fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert backend.ran == []
    assert (backend.root / REL).read_bytes() == b"japanese"


def test_run_fetches_runs_and_records(backend, tmp_path):
    release, exe, digest = _fakes(tmp_path)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert backend.ran == [[str(exe)]]
    record = externalpatch.load_record(backend.root, TOOL.id)
    assert record and record.tag == "patcher-v0.6.18" and record.exe_sha256 == digest
    assert list(record.files) == [REL]
    assert externalops.status(backend, TOOL.id) == "applied"


def test_run_blocked_by_unknown_tool_id(backend, tmp_path):
    with pytest.raises(BackendError, match="no tool"):
        externalops.run(backend, "nope", consent=True)


def test_run_turns_tool_errors_into_backend_errors(backend, tmp_path):
    def boom(tool):
        raise externalpatch.ExternalToolError("could not look up the latest CPDD release: offline")

    with pytest.raises(BackendError, match="offline"):
        externalops.run(backend, TOOL.id, consent=True, fetch_release=boom)
    assert backend.ran == []


def test_run_that_changes_nothing_says_so(tmp_path):
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2"}')
    backend = FakeBackend(root, edits=False)
    release, exe, _ = _fakes(tmp_path)
    with pytest.raises(BackendError) as err:
        externalops.run(backend, TOOL.id, consent=True,
                        fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    # Not translated and nothing applied: say what to do, not just what did not happen.
    assert str(err.value) == (
        "CPDD closed without changing the game files, so the game is still in Japanese. "
        "Open CPDD again, choose your language and apply it before closing it."
    )


def test_closing_cpdd_over_a_translated_game_is_not_an_error(backend, tmp_path):
    """#2054: opening CPDD on a translated game and closing it failed after 26 min."""
    first = _run(backend, tmp_path)
    assert externalops.status(backend, TOOL.id) == "applied"
    backend.edits = False  # this time the player only looks, or applies the same language
    backend.ctx.events.clear()
    again = _run(backend, tmp_path)
    assert again == first
    assert externalops.status(backend, TOOL.id) == "applied"
    done = [e.message for e in backend.ctx.events if e.kind == "done"]
    assert done == [
        "CPDD closed without changes: the translation is still in place. "
        "Press Launch in Nadare to play."
    ]


def test_status_after_repair_is_undone(backend, tmp_path):
    release, exe, _ = _fakes(tmp_path)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    (backend.root / REL).write_bytes(b"japanese")
    assert externalops.status(backend, TOOL.id) == "undone"


def _kibotl_on(monkeypatch, *, in_place: bool) -> list:
    """A KiboTL record in the install; returns the reverts Nadare made, in order."""
    from types import SimpleNamespace

    from nadare.core import patches

    records = [SimpleNamespace(id="kibotl-en")]
    reverts: list = []
    monkeypatch.setattr(patches, "applied_patches", lambda root: tuple(records))
    monkeypatch.setattr(patches, "in_place", lambda root, record: in_place)
    monkeypatch.setattr(patches, "recover", lambda root: None)

    def revert(root, patch_id, *, keep_backups=True):
        reverts.append((patch_id, keep_backups))
        records.clear()

    monkeypatch.setattr(patches, "revert", revert)
    return reverts


def test_run_removes_kibotl_first_then_runs(backend, tmp_path, monkeypatch):
    """#2054: KiboTL is retired; picking a language takes it out instead of refusing."""
    reverts = _kibotl_on(monkeypatch, in_place=True)
    said: list[str] = []
    backend.info = said.append
    release, exe, _ = _fakes(tmp_path)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert reverts == [("kibotl-en", False)]
    assert backend.ran == [[str(exe)]]
    assert any("KiboTL" in line for line in said)


def test_a_failed_kibotl_removal_stops_before_the_tool(backend, tmp_path, monkeypatch):
    from nadare.core import patches

    _kibotl_on(monkeypatch, in_place=True)

    def broken(root, patch_id, *, keep_backups=True):
        raise patches.PatchError("a backup does not match")

    monkeypatch.setattr(patches, "revert", broken)
    release, exe, _ = _fakes(tmp_path)
    with pytest.raises(BackendError, match="KiboTL"):
        externalops.run(backend, TOOL.id, consent=True,
                        fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert backend.ran == []  # the patcher was fetched, never started


def test_run_starts_the_tool_in_the_game_folder(backend, tmp_path):
    """Review M1: not in Nadare's exe cache, where a patcher looking at its cwd finds nothing."""
    release, exe, _ = _fakes(tmp_path)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert backend.cwd == backend.root


def test_forget_refuses_while_the_edits_are_in_place(backend, tmp_path):
    """Review M6: forgetting would drop the only guard against stacking KiboTL on CPDD."""
    release, exe, _ = _fakes(tmp_path)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    with pytest.raises(BackendError, match="Restore Japanese"):
        externalops.forget(backend, TOOL.id)
    assert externalops.status(backend, TOOL.id) == "applied"
    (backend.root / REL).write_bytes(b"japanese")  # the originals are back
    externalops.forget(backend, TOOL.id)
    assert externalops.status(backend, TOOL.id) == "none"


def test_run_drops_a_kibotl_record_the_game_already_undid(backend, tmp_path, monkeypatch):
    """A game update rewrote every KiboTL file: the stale record goes, quietly."""
    reverts = _kibotl_on(monkeypatch, in_place=False)
    said: list[str] = []
    backend.info = said.append
    release, exe, _ = _fakes(tmp_path)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert reverts == [("kibotl-en", False)]  # revert keeps files the game rewrote
    assert backend.ran == [[str(exe)]]
    assert not any("KiboTL" in line for line in said)


# ---------------------------------------------------------------- real-run findings (2026-11-30)


def _run(backend, tmp_path):
    release, exe, _ = _fakes(tmp_path)
    return externalops.run(backend, TOOL.id, consent=True,
                           fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)


def test_run_links_a_game_installed_elsewhere_into_the_prefix(backend, tmp_path):
    """CPDD only accepts a game folder on the prefix's C: drive (not Z:, not other drives)."""
    _run(backend, tmp_path)
    assert backend.saw_game_at_prefix_path
    link = backend.prefix() / TOOL.prefix_path
    assert link.is_symlink() and link.resolve() == backend.root.resolve()


def test_run_needs_no_link_for_the_default_install(tmp_path):
    prefix = tmp_path / "prefix"
    root = prefix / TOOL.prefix_path
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2"}')
    backend = FakeBackend(root)
    backend.prefix = lambda: prefix
    _run(backend, tmp_path)
    assert backend.saw_game_at_prefix_path
    assert not root.is_symlink()


def test_run_replaces_a_link_left_from_an_older_folder(backend, tmp_path):
    link = backend.prefix() / TOOL.prefix_path
    link.parent.mkdir(parents=True)
    old = tmp_path / "old-game"
    old.mkdir()
    link.symlink_to(old)
    _run(backend, tmp_path)
    assert link.resolve() == backend.root.resolve()


def test_run_refuses_when_another_folder_holds_that_path(backend, tmp_path):
    other = backend.prefix() / TOOL.prefix_path
    other.mkdir(parents=True)
    (other / "keep.txt").write_text("someone else's")
    with pytest.raises(BackendError, match="YostarGames"):
        _run(backend, tmp_path)
    assert backend.ran == []
    assert (other / "keep.txt").read_text() == "someone else's"


def test_run_writes_the_launcher_config_first(backend, tmp_path):
    _run(backend, tmp_path)
    assert backend.saw_launcher_config


def test_run_without_a_known_game_version_runs_nothing(backend, tmp_path):
    (backend.root / ".nadare-version.json").unlink()
    with pytest.raises(BackendError, match="game version"):
        _run(backend, tmp_path)
    assert backend.ran == []


def test_record_names_the_build_after_the_run(backend, tmp_path):
    manifests = backend.root / "AzurPromiliaJP_Data/.res/pkg/ManifestFiles"
    manifests.mkdir(parents=True)
    (manifests / "0release_pkg_3283940.bytes").write_bytes(b"old")
    real_run = backend.run_in_prefix

    def run_and_update(args, cwd):
        (manifests / "0release_pkg_3299062.bytes").write_bytes(b"new")
        return real_run(args, cwd)

    backend.run_in_prefix = run_and_update
    assert _run(backend, tmp_path).game_build == "3299062"


def test_run_says_how_to_undo(backend, tmp_path):
    _run(backend, tmp_path)
    assert any("Restore Japanese" in line for line in backend.said)


def test_a_restore_run_is_reported_and_leaves_no_record(backend, tmp_path):
    marker = backend.root / TOOL.marker
    marker.write_bytes(b"japanese assets")
    real_run = backend.run_in_prefix

    def apply(args, cwd):
        marker.write_bytes(b"english assets")
        return real_run(args, cwd)

    backend.run_in_prefix = apply
    _run(backend, tmp_path)
    assert externalops.status(backend, TOOL.id) == "applied"

    def restore(args, cwd):
        marker.write_bytes(b"japanese assets")
        (backend.root / REL).write_bytes(b"japanese")
        return 0

    backend.run_in_prefix = restore
    assert _run(backend, tmp_path) is None
    assert externalops.status(backend, TOOL.id) == "none"
    assert any("Japanese files are back" in line for line in backend.said)
    done = [e.message for e in backend.ctx.events if e.kind == "done"]
    assert done[-1] == "CPDD's translation is off: the Japanese text is back."


def test_status_line_for_partly_changed_files_says_to_apply_again(backend, tmp_path, monkeypatch):
    release, exe, _ = _fakes(tmp_path)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    monkeypatch.setattr(externalpatch, "state", lambda root, record: "partial")
    line = externalops.status_line(backend, TOOL)
    assert line.startswith("cpdd-en partial (CPDD patcher-v0.6.18)")
    assert line.endswith(TOOL.partial_hint)
    monkeypatch.setattr(externalpatch, "state", lambda root, record: "applied")
    assert externalops.status_line(backend, TOOL) == "cpdd-en applied (CPDD patcher-v0.6.18)"


# ---- offline and old copies (rc3) ----------------------------------------------------------
def _offline(tool):
    raise externalpatch.ReleaseLookupError(
        "could not look up the latest CPDD release: network is unreachable"
    )


def _cache():
    from nadare.core import paths

    return paths.cache_dir() / "external" / TOOL.id


def test_offline_with_no_copy_says_so(backend):
    with pytest.raises(BackendError) as info:
        externalops.run(backend, TOOL.id, consent=True, fetch_release=_offline)
    assert "network is unreachable" in str(info.value)
    assert "no CPDD downloaded earlier" in str(info.value)
    assert backend.ran == []


def test_offline_runs_the_copy_downloaded_earlier(backend, monkeypatch):
    exe = _cache() / "patcher-v0.6.20" / TOOL.exe_asset
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(externalpatch, "cached_exe", lambda tool, cache: ("patcher-v0.6.20", exe))

    def no_fetch(*a, **k):
        raise AssertionError("fetched while offline")

    record = externalops.run(
        backend, TOOL.id, consent=True, fetch_release=_offline, fetch_exe=no_fetch
    )
    assert record is not None and record.tag == "patcher-v0.6.20"
    assert backend.ran
    steps = [e.message for e in backend.ctx.events if e.kind == "step"]
    assert any("GitHub cannot be reached" in m and "patcher-v0.6.20" in m for m in steps)


def test_other_lookup_errors_do_not_fall_back(backend, monkeypatch):
    monkeypatch.setattr(
        externalpatch, "cached_exe", lambda tool, cache: pytest.fail("used the offline copy")
    )

    def none_usable(tool):
        raise externalpatch.ExternalToolError("no usable CPDD release was found")

    with pytest.raises(BackendError, match="no usable"):
        externalops.run(backend, TOOL.id, consent=True, fetch_release=none_usable)


def test_a_run_removes_older_copies(backend, tmp_path, monkeypatch):
    release, exe, _ = _fakes(tmp_path)
    pruned = []
    monkeypatch.setattr(
        externalpatch, "prune_cache", lambda tool, cache, keep: pruned.append((cache, keep)) or 0
    )
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert pruned == [(_cache(), (release.tag,))]


def test_a_failed_prune_does_not_stop_the_run(backend, tmp_path, monkeypatch):
    release, exe, _ = _fakes(tmp_path)

    def boom(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(externalpatch, "prune_cache", boom)
    record = externalops.run(backend, TOOL.id, consent=True,
                             fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert record is not None


# ---- Neon review 12-01 -----------------------------------------------------------------------
def test_closing_cpdd_over_a_partly_reverted_game_says_to_apply_again(
    backend, tmp_path, monkeypatch
):
    """A game update put some Japanese back; closing CPDD without applying fixes nothing."""
    first = _run(backend, tmp_path)
    backend.edits = False
    backend.ctx.events.clear()
    monkeypatch.setattr(externalpatch, "state", lambda root, record: "partial")
    with pytest.raises(BackendError) as info:
        _run(backend, tmp_path)
    assert str(info.value) == (
        "CPDD closed without changes, and a game update put some Japanese text back. "
        "Open CPDD, apply your language again and close it, then press Launch."
    )
    assert not [e for e in backend.ctx.events if e.kind == "done"]
    assert externalpatch.load_record(backend.root, TOOL.id) == first  # the record stays


def test_the_offline_note_stays_on_the_open_line(backend, monkeypatch):
    """The page shows only the last step, so the offline note must be on the open line."""
    exe = _cache() / "patcher-v0.6.20" / TOOL.exe_asset
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(externalpatch, "cached_exe", lambda tool, cache: ("patcher-v0.6.20", exe))

    def no_fetch(*a, **k):
        raise AssertionError("fetched while offline")

    externalops.run(backend, TOOL.id, consent=True, fetch_release=_offline, fetch_exe=no_fetch)
    steps = [e.message for e in backend.ctx.events if e.kind == "step"]
    assert steps[-1].startswith(externalops.open_step(TOOL))
    assert "downloaded earlier (patcher-v0.6.20)" in steps[-1]


def test_the_freed_space_is_reported(backend, tmp_path, monkeypatch):
    release, exe, _ = _fakes(tmp_path)
    monkeypatch.setattr(externalpatch, "prune_cache", lambda tool, cache, keep: 26_278_400)
    externalops.run(backend, TOOL.id, consent=True,
                    fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)
    assert "Removed older CPDD copies (25 MiB)" in backend.said
