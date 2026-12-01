# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""External patch tools (CPDD): release pick, checksum, change record, state."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from nadare.core import externalpatch as ep

TOOL = ep.CPDD_EN


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _release(tag: str, *, pre: bool = False, draft: bool = False, assets=None) -> dict:
    if assets is None:
        base = f"https://github.com/Lani27/azur-promilia-english-patch/releases/download/{tag}/"
        assets = [
            {
                "name": "AzurPromiliaEnglish.exe",
                "browser_download_url": base + "AzurPromiliaEnglish.exe",
            },
            {"name": "SHA256SUMS.txt", "browser_download_url": base + "SHA256SUMS.txt"},
        ]
    return {"tag_name": tag, "prerelease": pre, "draft": draft, "assets": assets}


# ---------------------------------------------------------------- release pick


def test_pick_release_takes_newest_patcher_release():
    rels = [
        _release("language-fr-20261130-ui.1"),
        _release("data-ui-dialogue-20261130", pre=True),
        _release("patcher-v0.6.18"),
        _release("patcher-v0.6.17"),
    ]
    assert ep.pick_release(rels, TOOL).tag == "patcher-v0.6.18"


def test_pick_release_skips_prerelease_draft_and_missing_assets():
    rels = [
        _release("patcher-v0.7.0", pre=True),
        _release("patcher-v0.6.99", draft=True),
        _release("patcher-v0.6.50", assets=[]),
        _release("patcher-v0.6.18"),
    ]
    assert ep.pick_release(rels, TOOL).tag == "patcher-v0.6.18"


def test_pick_release_none_when_nothing_fits():
    assert ep.pick_release([_release("language-es-1")], TOOL) is None
    assert ep.pick_release([], TOOL) is None


def test_pick_release_refuses_asset_urls_off_the_authors_repo():
    evil = _release(
        "patcher-v0.6.18",
        assets=[
            {
                "name": "AzurPromiliaEnglish.exe",
                "browser_download_url": "https://evil.example/a.exe",
            },
            {"name": "SHA256SUMS.txt", "browser_download_url": "https://evil.example/s.txt"},
        ],
    )
    assert ep.pick_release([evil], TOOL) is None


def test_pick_release_orders_versions_numerically_not_by_text():
    rels = [_release("patcher-v0.6.9"), _release("patcher-v0.6.18"), _release("patcher-v0.6.10")]
    assert ep.pick_release(rels, TOOL).tag == "patcher-v0.6.18"


# ---------------------------------------------------------------- checksums


def test_parse_sums_finds_the_exe_hash():
    digest = _sha(b"exe")
    text = f"{digest}  AzurPromiliaEnglish.exe\n"
    assert ep.parse_sums(text, "AzurPromiliaEnglish.exe") == digest


def test_parse_sums_accepts_star_binary_marker_and_crlf():
    digest = _sha(b"exe")
    text = f"{digest} *AzurPromiliaEnglish.exe\r\n"
    assert ep.parse_sums(text, "AzurPromiliaEnglish.exe") == digest


def test_parse_sums_rejects_missing_or_malformed():
    with pytest.raises(ep.ExternalToolError):
        ep.parse_sums("nothing here\n", "AzurPromiliaEnglish.exe")
    with pytest.raises(ep.ExternalToolError):
        ep.parse_sums("zz  AzurPromiliaEnglish.exe\n", "AzurPromiliaEnglish.exe")


# ---------------------------------------------------------------- snapshot / change record


def _install(tmp_path: Path) -> Path:
    root = tmp_path / "game"
    res = root / "AzurPromiliaJP_Data" / ".res" / "pkg" / "BundleFiles"
    res.mkdir(parents=True)
    (res / "a.r").write_bytes(b"alpha")
    (res / "b.r").write_bytes(b"beta")
    (root / "other.txt").write_bytes(b"outside the scan")
    return root


def test_snapshot_lists_only_scan_paths(tmp_path):
    root = _install(tmp_path)
    snap = ep.snapshot(root, TOOL.scan_paths)
    assert set(snap) == {
        "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r",
        "AzurPromiliaJP_Data/.res/pkg/BundleFiles/b.r",
    }


def test_changed_files_detects_size_change_and_new_files(tmp_path):
    root = _install(tmp_path)
    before = ep.snapshot(root, TOOL.scan_paths)
    res = root / "AzurPromiliaJP_Data" / ".res" / "pkg" / "BundleFiles"
    (res / "a.r").write_bytes(b"alpha-longer")
    (res / "c.r").write_bytes(b"new")
    after = ep.snapshot(root, TOOL.scan_paths)
    assert ep.changed_files(before, after) == [
        "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r",
        "AzurPromiliaJP_Data/.res/pkg/BundleFiles/c.r",
    ]


def test_changed_files_detects_same_size_rewrite_via_mtime(tmp_path):
    import os

    root = _install(tmp_path)
    target = root / "AzurPromiliaJP_Data" / ".res" / "pkg" / "BundleFiles" / "a.r"
    before = ep.snapshot(root, TOOL.scan_paths)
    target.write_bytes(b"ALPHA")
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    after = ep.snapshot(root, TOOL.scan_paths)
    assert ep.changed_files(before, after) == ["AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"]


def test_changed_files_ignores_deleted(tmp_path):
    root = _install(tmp_path)
    before = ep.snapshot(root, TOOL.scan_paths)
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles/b.r").unlink()
    after = ep.snapshot(root, TOOL.scan_paths)
    assert ep.changed_files(before, after) == []


def test_record_roundtrip_and_state(tmp_path):
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
    rec = ep.make_record(
        TOOL, root, tag="patcher-v0.6.18", exe_sha256="ab" * 32, changed=[rel], game_build="3273853"
    )
    ep.save_record(root, rec)
    loaded = ep.load_record(root, TOOL.id)
    assert loaded == rec
    assert ep.state(root, loaded) == "applied"
    # the game (or Repair files) rewrites the file
    (root / rel).write_bytes(b"restored original")
    assert ep.state(root, loaded) == "undone"


def test_state_undone_when_file_missing(tmp_path):
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
    rec = ep.make_record(TOOL, root, tag="t", exe_sha256="ab" * 32, changed=[rel], game_build=None)
    (root / rel).unlink()
    assert ep.state(root, rec) == "undone"


def test_state_partial_when_only_some_files_were_restored(tmp_path):
    """Review H1: one file rewritten by an update, the other still the tool's: still blocks."""
    root = _install(tmp_path)
    a = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
    b = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/b.r"
    rec = ep.make_record(TOOL, root, tag="t", exe_sha256="ab" * 32, changed=[a, b], game_build=None)
    ep.save_record(root, rec)
    (root / a).write_bytes(b"restored original")
    assert ep.state(root, rec) == "partial"
    assert ep.blocking_message(root)
    (root / b).unlink()
    assert ep.state(root, rec) == "undone"
    assert ep.blocking_message(root) is None


def test_fetch_exe_refuses_urls_outside_github(tmp_path):
    release = ep.Release(
        tag="patcher-v0.6.18", exe_url="https://evil.example/x.exe", sums_url="https://github.com/s"
    )
    with pytest.raises(ep.ExternalToolError, match="GitHub"):
        ep.fetch_exe(
            TOOL, release, tmp_path, get_text=lambda u: "", download_file=lambda *a, **k: None
        )


def test_record_with_no_changed_files_is_not_saved_as_applied(tmp_path):
    root = _install(tmp_path)
    with pytest.raises(ep.ExternalToolError):
        ep.make_record(TOOL, root, tag="t", exe_sha256="ab" * 32, changed=[], game_build=None)


def test_load_record_missing_or_corrupt_is_none(tmp_path):
    root = _install(tmp_path)
    assert ep.load_record(root, TOOL.id) is None
    d = root / ".nadare-external"
    d.mkdir()
    (d / "state.json").write_text("{not json")
    assert ep.load_record(root, TOOL.id) is None


def test_record_paths_cannot_escape_the_install(tmp_path):
    root = _install(tmp_path)
    with pytest.raises(ep.ExternalToolError):
        ep.make_record(
            TOOL, root, tag="t", exe_sha256="ab" * 32, changed=["../outside"], game_build=None
        )


def test_clear_record(tmp_path):
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
    ep.save_record(
        root,
        ep.make_record(TOOL, root, tag="t", exe_sha256="ab" * 32, changed=[rel], game_build=None),
    )
    ep.clear_record(root, TOOL.id)
    assert ep.load_record(root, TOOL.id) is None
    ep.clear_record(root, TOOL.id)  # idempotent


# ---------------------------------------------------------------- fetch + run


def test_fetch_exe_verifies_checksum(tmp_path):
    exe = b"MZ fake exe"
    rel = ep.Release(
        tag="patcher-v0.6.18",
        exe_url="https://github.com/x/exe",
        sums_url="https://github.com/x/sums",
    )
    calls = {}

    def fake_text(url):
        calls["sums"] = url
        return f"{_sha(exe)}  AzurPromiliaEnglish.exe\n"

    def fake_download(url, dest, expected_sha256, **_):
        calls["exe"] = (url, expected_sha256)
        Path(dest).write_bytes(exe)

    path = ep.fetch_exe(
        TOOL, rel, tmp_path / "cache", get_text=fake_text, download_file=fake_download
    )
    assert path.read_bytes() == exe
    assert calls["exe"][1] == _sha(exe)
    assert path.parent.name == "patcher-v0.6.18"


def test_fetch_exe_refuses_bad_tag_for_a_path(tmp_path):
    rel = ep.Release(
        tag="../../etc", exe_url="https://github.com/x", sums_url="https://github.com/x"
    )
    with pytest.raises(ep.ExternalToolError):
        ep.fetch_exe(TOOL, rel, tmp_path, get_text=lambda u: "", download_file=lambda *a, **k: None)


def test_run_tool_requires_consent(tmp_path):
    root = _install(tmp_path)
    with pytest.raises(ep.ExternalToolError):
        ep.run_tool(
            TOOL,
            root,
            tmp_path / "x.exe",
            tag="t",
            exe_sha256="ab" * 32,
            run_in_prefix=lambda args: 0,
            consent=False,
            game_build=None,
        )


def test_run_tool_records_changed_files(tmp_path):
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"

    def fake_run(args):
        assert args == [str(tmp_path / "x.exe")]
        (root / rel).write_bytes(b"english now")
        return 0

    rec = ep.run_tool(
        TOOL,
        root,
        tmp_path / "x.exe",
        tag="patcher-v0.6.18",
        exe_sha256="ab" * 32,
        run_in_prefix=fake_run,
        consent=True,
        game_build="3273853",
    )
    assert list(rec.files) == [rel]
    assert ep.load_record(root, TOOL.id) == rec


def test_run_tool_changes_nothing_means_no_record(tmp_path):
    root = _install(tmp_path)
    with pytest.raises(ep.ExternalToolError):
        ep.run_tool(
            TOOL,
            root,
            tmp_path / "x.exe",
            tag="t",
            exe_sha256="ab" * 32,
            run_in_prefix=lambda a: 0,
            consent=True,
            game_build=None,
        )
    assert ep.load_record(root, TOOL.id) is None


def test_run_tool_nonzero_exit_records_the_changes_and_reports_the_failure(tmp_path):
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"

    def fake_run(args):
        (root / rel).write_bytes(b"x" * 99)
        return 1

    with pytest.raises(ep.ExternalToolError, match="exited with code 1 after changing 1"):
        ep.run_tool(
            TOOL,
            root,
            tmp_path / "x.exe",
            tag="t",
            exe_sha256="ab" * 32,
            run_in_prefix=fake_run,
            consent=True,
            game_build=None,
        )
    rec = ep.load_record(root, TOOL.id)
    assert rec and list(rec.files) == [rel]
    assert ep.blocking_message(root)


def test_run_tool_interrupted_still_records_what_changed(tmp_path):
    """A stop or crash mid-run must not leave the tool's edits unguarded (review H2)."""
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"

    class Stop(Exception):
        pass

    def fake_run(args):
        (root / rel).write_bytes(b"half written")
        raise Stop()

    with pytest.raises(Stop):
        ep.run_tool(
            TOOL,
            root,
            tmp_path / "x.exe",
            tag="t",
            exe_sha256="ab" * 32,
            run_in_prefix=fake_run,
            consent=True,
            game_build=None,
        )
    rec = ep.load_record(root, TOOL.id)
    assert rec and list(rec.files) == [rel]
    assert ep.blocking_message(root)


def test_run_tool_failed_exit_without_changes_names_the_exit_code(tmp_path):
    root = _install(tmp_path)
    with pytest.raises(ep.ExternalToolError, match="exited with code 3"):
        ep.run_tool(
            TOOL,
            root,
            tmp_path / "x.exe",
            tag="t",
            exe_sha256="ab" * 32,
            run_in_prefix=lambda a: 3,
            consent=True,
            game_build=None,
        )
    assert ep.load_record(root, TOOL.id) is None


# ---------------------------------------------------------------- guard for other patches


def test_external_guard_blocks_when_applied(tmp_path):
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
    ep.save_record(
        root,
        ep.make_record(TOOL, root, tag="t", exe_sha256="ab" * 32, changed=[rel], game_build=None),
    )
    msg = ep.blocking_message(root)
    assert msg and "CPDD" in msg and "Restore Japanese" in msg


def test_external_guard_silent_when_none_or_undone(tmp_path):
    root = _install(tmp_path)
    assert ep.blocking_message(root) is None
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
    ep.save_record(
        root,
        ep.make_record(TOOL, root, tag="t", exe_sha256="ab" * 32, changed=[rel], game_build=None),
    )
    (root / rel).write_bytes(b"repaired")
    assert ep.blocking_message(root) is None


# ---------------------------------------------------------------- real-run findings (2026-11-30)


def test_snapshot_takes_a_listed_file_as_well_as_folders(tmp_path):
    """CPDD rewrites AzurPromiliaJP_Data/resources.assets, outside the .res folders."""
    root = _install(tmp_path)
    (root / "AzurPromiliaJP_Data" / "resources.assets").write_bytes(b"startup text")
    assert "AzurPromiliaJP_Data/resources.assets" in TOOL.scan_paths
    assert "AzurPromiliaJP_Data/resources.assets" in ep.snapshot(root, TOOL.scan_paths)


def test_run_tool_reads_the_game_build_after_the_run(tmp_path):
    """CPDD can download an official update before patching: the record names the new build."""
    root = _install(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
    builds = iter(["3299062"])

    def fake_run(args):
        (root / rel).write_bytes(b"english now")
        return 0

    rec = ep.run_tool(
        TOOL, root, tmp_path / "x.exe", tag="t", exe_sha256="ab" * 32,
        run_in_prefix=fake_run, consent=True, game_build=lambda: next(builds),
    )
    assert rec.game_build == "3299062"


def _version(root: Path, version: str) -> None:
    (root / ".nadare-version.json").write_text(f'{{"version": "{version}"}}')


def test_launcher_config_is_written_from_the_installed_version(tmp_path):
    """CPDD reads name, params and version from the official launcher's file (real run)."""
    import json

    root = _install(tmp_path)
    _version(root, "1.0.2")
    ep.write_launcher_config(TOOL, root)
    data = json.loads((root / "game-launcher-config.json").read_text())
    assert data["name"] == "AzurPromiliaJP.exe"
    assert data["params"] == ["-start=azurpromilia_launcher"]
    assert data["version"] == "1.0.2"
    assert data["written_by"] == "Nadare"


def test_launcher_config_follows_a_game_update(tmp_path):
    import json

    root = _install(tmp_path)
    _version(root, "1.0.2")
    ep.write_launcher_config(TOOL, root)
    _version(root, "1.0.3")
    ep.write_launcher_config(TOOL, root)
    assert json.loads((root / "game-launcher-config.json").read_text())["version"] == "1.0.3"


def test_launcher_config_from_the_official_launcher_is_left_alone(tmp_path):
    root = _install(tmp_path)
    _version(root, "1.0.2")
    official = (
        '{"name": "AzurPromiliaJP", "params": ["-start=azurpromilia_launcher"], "version": "1.0.1"}'
    )
    (root / "game-launcher-config.json").write_text(official)
    ep.write_launcher_config(TOOL, root)
    assert (root / "game-launcher-config.json").read_text() == official


def test_launcher_config_needs_a_known_game_version(tmp_path):
    root = _install(tmp_path)
    with pytest.raises(ep.ExternalToolError, match="game version"):
        ep.write_launcher_config(TOOL, root)
    assert not (root / "game-launcher-config.json").exists()


def test_cpdd_wants_the_game_at_its_default_c_drive_path():
    assert TOOL.prefix_path == "drive_c/YostarGames/AZUPRO_JP"


# ---------------------------------------------------------------- undo is CPDD's Restore Japanese


MARKER = "AzurPromiliaJP_Data/resources.assets"
BUNDLE = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"


def _with_marker(tmp_path: Path) -> Path:
    root = _install(tmp_path)
    (root / MARKER).write_bytes(b"japanese assets")
    return root


def _run(root: Path, tmp_path: Path, edit, code: int = 0):
    def fake_run(args):
        edit()
        return code

    return ep.run_tool(TOOL, root, tmp_path / "x.exe", tag="patcher-v0.6.20",
                       exe_sha256="ab" * 32, run_in_prefix=fake_run, consent=True,
                       game_build=None)


def _apply(root: Path):
    (root / MARKER).write_bytes(b"english assets")
    (root / BUNDLE).write_bytes(b"english bundle")


def _restore(root: Path):
    (root / MARKER).write_bytes(b"japanese assets")
    (root / BUNDLE).write_bytes(b"alpha")


def test_cpdd_undo_is_its_own_restore_japanese():
    assert TOOL.marker == MARKER
    assert "Restore Japanese" in TOOL.undo_hint
    assert "Restore Japanese" in TOOL.notice
    assert "Repair files" not in TOOL.notice


def test_first_apply_keeps_the_original_marker_hash(tmp_path):
    root = _with_marker(tmp_path)
    rec = _run(root, tmp_path, lambda: _apply(root))
    assert rec is not None and rec.marker_sha256 == _sha(b"japanese assets")
    assert ep.load_record(root, TOOL.id) == rec
    assert ep.state(root, rec) == "applied"


def test_a_restore_run_drops_the_record(tmp_path):
    root = _with_marker(tmp_path)
    _run(root, tmp_path, lambda: _apply(root))
    assert _run(root, tmp_path, lambda: _restore(root)) is None
    assert ep.load_record(root, TOOL.id) is None
    assert ep.blocking_message(root) is None


def test_a_restore_run_that_also_fetched_an_update_drops_the_record(tmp_path):
    """CPDD can download official files in the same run: they are not its edits."""
    root = _with_marker(tmp_path)
    _run(root, tmp_path, lambda: _apply(root))

    def restore_and_update():
        _restore(root)
        (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles/new.r").write_bytes(b"official")

    assert _run(root, tmp_path, restore_and_update) is None
    assert ep.load_record(root, TOOL.id) is None


def test_a_reapply_keeps_the_first_original(tmp_path):
    root = _with_marker(tmp_path)
    _run(root, tmp_path, lambda: _apply(root))
    rec = _run(root, tmp_path, lambda: (root / MARKER).write_bytes(b"newer english assets"))
    assert rec is not None and rec.marker_sha256 == _sha(b"japanese assets")


def test_a_run_that_leaves_the_marker_alone_records_no_patch(tmp_path):
    """Only an official update downloaded, English never went on: nothing to guard."""
    root = _with_marker(tmp_path)
    rel = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/new.r"
    assert _run(root, tmp_path, lambda: (root / rel).write_bytes(b"official")) is None
    assert ep.load_record(root, TOOL.id) is None


def test_a_restore_that_exits_badly_still_drops_the_record_and_says_so(tmp_path):
    root = _with_marker(tmp_path)
    _run(root, tmp_path, lambda: _apply(root))
    with pytest.raises(ep.ExternalToolError, match="code 1.*Japanese"):
        _run(root, tmp_path, lambda: _restore(root), code=1)
    assert ep.load_record(root, TOOL.id) is None


def test_failed_apply_names_restore_japanese(tmp_path):
    root = _with_marker(tmp_path)
    with pytest.raises(ep.ExternalToolError, match="Restore Japanese"):
        _run(root, tmp_path, lambda: _apply(root), code=1)
    assert ep.load_record(root, TOOL.id) is not None


def test_state_is_undone_once_the_original_marker_is_back(tmp_path):
    """A restore run outside Nadare (CPDD started by hand) is seen too."""
    root = _with_marker(tmp_path)
    rec = _run(root, tmp_path, lambda: _apply(root))
    (root / MARKER).write_bytes(b"japanese assets")
    assert ep.state(root, rec) == "undone"


def test_without_the_marker_file_the_old_rules_hold(tmp_path):
    root = _install(tmp_path)
    rec = _run(root, tmp_path, lambda: (root / BUNDLE).write_bytes(b"english"))
    assert rec is not None and rec.marker_sha256 is None
    assert ep.state(root, rec) == "applied"


def test_the_notice_says_to_apply_again_after_a_game_update():
    # A game update replaces some patched files; the game can then hang on its restart.
    assert "game update" in TOOL.notice
    assert "game update" in TOOL.partial_hint
    assert "apply your language" in TOOL.partial_hint


def test_the_notice_gives_the_steps_before_the_risks():
    """rc3: players did not know CPDD is a one-time step; Play stays in Nadare."""
    notice = TOOL.notice
    steps = notice.index("1. ")
    assert steps < notice.index("closed-source")
    assert "Press Launch in Nadare" in notice
    assert "CPDD does not need to be open" in notice
    assert "Restore Japanese" in notice


def test_the_notice_says_nadare_offers_cpdd_for_the_translation_only():
    """#2054: offered for the translation; its mods are not endorsed or supported."""
    notice = TOOL.notice
    assert "translation only" in notice and "mods" in notice
    assert "not endorse" in notice and "cannot help" in notice


def test_cpdd_offers_its_languages_in_the_language_list():
    """One list (#2054): the page and the notice hint read TRANSLATIONS, not a copy."""
    assert not hasattr(TOOL, "languages")
    assert [t.language for t in ep.TRANSLATIONS if t.tool_id == TOOL.id] == ["English"]


# ---------------------------------------------------------------- offline copy and old copies (rc3)
def _rel(tag: str) -> ep.Release:
    return ep.Release(tag=tag, exe_url="https://github.com/x/exe", sums_url="https://github.com/x/sums")


def _fetch(tmp_path, tag: str, exe: bytes = b"MZ fake exe") -> Path:
    return ep.fetch_exe(
        TOOL,
        _rel(tag),
        tmp_path / "cache",
        get_text=lambda url: f"{_sha(exe)}  AzurPromiliaEnglish.exe\n",
        download_file=lambda url, dest, expected_sha256, **_: Path(dest).write_bytes(exe),
    )


def test_fetch_release_names_a_failed_lookup_apart_from_no_release():
    def offline(*a, **k):
        raise OSError("network is unreachable")

    with pytest.raises(ep.ReleaseLookupError):
        ep.fetch_release(TOOL, fetch_json=offline)
    with pytest.raises(ep.ExternalToolError) as info:
        ep.fetch_release(TOOL, fetch_json=lambda *a, **k: [])
    assert not isinstance(info.value, ep.ReleaseLookupError)


def test_a_verified_exe_is_the_offline_copy(tmp_path):
    assert ep.cached_exe(TOOL, tmp_path / "cache") is None
    path = _fetch(tmp_path, "patcher-v0.6.20")
    assert ep.cached_exe(TOOL, tmp_path / "cache") == ("patcher-v0.6.20", path)


def test_an_exe_cached_before_rc3_becomes_the_offline_copy_on_the_next_online_run(tmp_path):
    exe = b"MZ fake exe"
    dest = tmp_path / "cache" / "patcher-v0.6.20" / "AzurPromiliaEnglish.exe"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(exe)
    assert ep.cached_exe(TOOL, tmp_path / "cache") is None  # never checked against SHA256SUMS
    _fetch(tmp_path, "patcher-v0.6.20", exe)  # the cache hit records the check
    assert ep.cached_exe(TOOL, tmp_path / "cache") == ("patcher-v0.6.20", dest)


def test_a_changed_exe_is_not_the_offline_copy(tmp_path):
    path = _fetch(tmp_path, "patcher-v0.6.20")
    path.write_bytes(b"something else")
    assert ep.cached_exe(TOOL, tmp_path / "cache") is None


def test_the_offline_copy_is_the_newest_version(tmp_path):
    _fetch(tmp_path, "patcher-v0.6.9")
    newest = _fetch(tmp_path, "patcher-v0.6.20")
    assert ep.cached_exe(TOOL, tmp_path / "cache") == ("patcher-v0.6.20", newest)


def test_prune_keeps_only_the_version_in_use(tmp_path):
    _fetch(tmp_path, "patcher-v0.6.19")
    _fetch(tmp_path, "patcher-v0.6.20")
    stray = tmp_path / "cache" / "notes.txt"
    stray.write_text("not ours")
    other = tmp_path / "cache" / "something-else"
    other.mkdir()
    freed = ep.prune_cache(TOOL, tmp_path / "cache", keep="patcher-v0.6.20")
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == [
        "notes.txt",
        "patcher-v0.6.20",
        "something-else",
    ]
    assert freed > 0


def test_prune_of_a_missing_cache_is_a_no_op(tmp_path):
    assert ep.prune_cache(TOOL, tmp_path / "nothing", keep="patcher-v0.6.20") == 0


def test_the_notice_says_cpdds_launch_button_works_and_what_nadare_shows_then():
    """Players do start the game from CPDD; it reads the launcher config Nadare writes."""
    assert "CPDD's own Launch game button works too" in TOOL.notice
    assert "until you close the game and CPDD" in TOOL.notice
    assert "not the Launch game button" not in TOOL.notice



# ---------------------------------------------------------------- Neon review 12-01
def test_a_symlinked_exe_is_not_the_offline_copy(tmp_path):
    path = _fetch(tmp_path, "patcher-v0.6.20")
    real = tmp_path / "elsewhere.exe"
    real.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(real)
    assert ep.cached_exe(TOOL, tmp_path / "cache") is None


def test_a_symlinked_note_is_not_trusted(tmp_path):
    path = _fetch(tmp_path, "patcher-v0.6.20")
    note = path.with_name(path.name + ".sha256")
    real = tmp_path / "note"
    real.write_text(note.read_text())
    note.unlink()
    note.symlink_to(real)
    assert ep.cached_exe(TOOL, tmp_path / "cache") is None


def test_an_unreadable_note_falls_back_to_an_older_verified_copy(tmp_path):
    older = _fetch(tmp_path, "patcher-v0.6.19")
    newer = _fetch(tmp_path, "patcher-v0.6.20")
    newer.with_name(newer.name + ".sha256").write_bytes(b"\xff\xfe not text")
    assert ep.cached_exe(TOOL, tmp_path / "cache") == ("patcher-v0.6.19", older)


def test_a_tampered_newer_copy_falls_back_to_an_older_verified_one(tmp_path):
    older = _fetch(tmp_path, "patcher-v0.6.19")
    newer = _fetch(tmp_path, "patcher-v0.6.20")
    newer.write_bytes(b"changed")
    assert ep.cached_exe(TOOL, tmp_path / "cache") == ("patcher-v0.6.19", older)


def test_prune_leaves_links_and_folders_without_a_version(tmp_path):
    _fetch(tmp_path, "patcher-v0.6.20")
    target = tmp_path / "keepme"
    target.mkdir()
    (target / "file").write_text("x")
    (tmp_path / "cache" / "patcher-v0.6.1").symlink_to(target)
    (tmp_path / "cache" / "patcher-v-backup").mkdir()
    ep.prune_cache(TOOL, tmp_path / "cache", keep="patcher-v0.6.20")
    assert (target / "file").is_file()
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == [
        "patcher-v-backup",
        "patcher-v0.6.1",
        "patcher-v0.6.20",
    ]


def test_prune_counts_files_in_subfolders(tmp_path):
    _fetch(tmp_path, "patcher-v0.6.20")
    old = tmp_path / "cache" / "patcher-v0.6.19" / "sub"
    old.mkdir(parents=True)
    (old / "f").write_bytes(b"x" * 1000)
    assert ep.prune_cache(TOOL, tmp_path / "cache", keep="patcher-v0.6.20") == 1000
