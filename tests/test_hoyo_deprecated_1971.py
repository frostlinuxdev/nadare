# SPDX-License-Identifier: GPL-3.0-or-later
"""#1971: Prune HoYoPlay's list of obsolete files after a successful HoYo install/update."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_catalog_sources import FakeFetch, fx

from nadare.core import directdl as dd
from nadare.core import sophon
from nadare.core.sources import hoyo

GENSHIN_BRANCHES = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
    "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=gopR6Cufr3"
)
GENSHIN_BUILD = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
    "?branch=main&package_id=ScSYQBFhu9&password=FakePass0002"
)
GENSHIN_PRE_BUILD = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
    "?branch=predownload&package_id=PrePkgId123&password=PrePass456"
)
GENSHIN_DEPRECATED = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameDeprecatedFileConfigs"
    "?launcher_id=VYTpXlbWo8&game_id=gopR6Cufr3"
)


def _deprecated_reply(names: list[str], *, game_id: str = "gopR6Cufr3") -> bytes:
    return json.dumps(
        {
            "retcode": 0,
            "message": "OK",
            "data": {
                "deprecated_file_configs": [
                    {
                        "game": {"id": game_id, "biz": "hk4e_global"},
                        "deprecated_files": [{"name": name} for name in names],
                    }
                ]
            },
        }
    ).encode()


def test_deprecated_files_reads_real_genshin_fixture():
    fetch = FakeFetch({GENSHIN_DEPRECATED: fx("hoyo_getGameDeprecatedFileConfigs_genshin.json")})

    names = hoyo.deprecated_files("hk4e_global", fetch)

    assert len(names) == 18
    assert "UnityPlayer.dll" in names
    assert "mhyprot2.Sys" in names
    assert "GenshinImpact_Data/Plugins/mihoyonet.dll" in names
    assert "GenshinImpact_Data/Native/UserAssembly.dll" in names
    assert [url for url, _ in fetch.calls] == [GENSHIN_DEPRECATED]


def test_deprecated_files_reads_matching_game_only():
    payload = json.dumps(
        {
            "retcode": 0,
            "message": "OK",
            "data": {
                "deprecated_file_configs": [
                    {
                        "game": {"id": "gopR6Cufr3", "biz": "hk4e_global"},
                        "deprecated_files": [
                            {"name": "GenshinImpact_Data/Plugins/mihoyonet.dll"},
                            {"name": "GenshinImpact_Data\\Plugins\\mhyprot2.Sys"},
                        ],
                    },
                    {
                        "game": {"id": "4ziysqXOQ8", "biz": "hkrpg_global"},
                        "deprecated_files": [{"name": "StarRail_Data/Plugins/old_hsr.dll"}],
                    },
                ]
            },
        }
    ).encode()
    fetch = FakeFetch({GENSHIN_DEPRECATED: payload})

    names = hoyo.deprecated_files("hk4e_global", fetch)

    assert names == (
        "GenshinImpact_Data/Plugins/mihoyonet.dll",
        "GenshinImpact_Data\\Plugins\\mhyprot2.Sys",
    )


def test_prune_removes_listed_regular_files_and_logs_count_and_names(tmp_path):
    root = tmp_path / "game"
    (root / "GenshinImpact_Data" / "Plugins").mkdir(parents=True)
    (root / "GenshinImpact_Data" / "Native").mkdir(parents=True)
    (root / "GenshinImpact_Data" / "Native" / "UserAssembly.dll").write_bytes(b"old")
    (root / "GenshinImpact_Data" / "Plugins" / "mihoyonet.dll").write_bytes(b"old")
    (root / "keep.dll").write_bytes(b"keep")
    fetch = FakeFetch({GENSHIN_DEPRECATED: fx("hoyo_getGameDeprecatedFileConfigs_genshin.json")})
    logs: list[str] = []

    removed = hoyo.prune_deprecated_files("hk4e_global", root, fetch=fetch, log_line=logs.append)

    assert removed == [
        "GenshinImpact_Data/Plugins/mihoyonet.dll",
        "GenshinImpact_Data/Native/UserAssembly.dll",
    ]
    assert not (root / "GenshinImpact_Data" / "Native" / "UserAssembly.dll").exists()
    assert not (root / "GenshinImpact_Data" / "Plugins" / "mihoyonet.dll").exists()
    assert (root / "keep.dll").read_bytes() == b"keep"
    assert len(logs) == 1
    assert "2" in logs[0]
    assert "GenshinImpact_Data/Native/UserAssembly.dll" in logs[0]
    assert "GenshinImpact_Data/Plugins/mihoyonet.dll" in logs[0]


def test_prune_normalizes_backslashes_and_rejects_absolute_and_dotdot(tmp_path):
    root = tmp_path / "game"
    (root / "sub").mkdir(parents=True)
    (root / ".nadare-state").mkdir(parents=True)
    outside = tmp_path / "outside.dll"
    outside.write_bytes(b"outside")
    inner = root / "sub" / "inner.dll"
    inner.write_bytes(b"inner")
    backslash_target = root / "sub" / "win_old.dll"
    backslash_target.write_bytes(b"old")
    state_file = root / ".nadare-state" / "keep"
    state_file.write_bytes(b"state")

    fetch = FakeFetch(
        {
            GENSHIN_DEPRECATED: _deprecated_reply(
                [
                    str(outside),
                    "/etc/passwd",
                    "C:\\Windows\\foo.dll",
                    "../outside.dll",
                    "sub/../sub/inner.dll",
                    ".nadare-state/keep",
                    "sub\\win_old.dll",
                ]
            )
        }
    )

    removed = hoyo.prune_deprecated_files("hk4e_global", root, fetch=fetch)

    assert removed == ["sub/win_old.dll"]
    assert not backslash_target.exists()
    assert outside.exists()
    assert inner.exists()
    assert state_file.exists()


def test_prune_rejects_symlinks_and_never_follows_them(tmp_path):
    root = tmp_path / "game"
    root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.dll"
    outside_file.write_bytes(b"secret")
    target_inside = root / "real.dll"
    target_inside.write_bytes(b"real")

    escape_link = root / "escape.dll"
    escape_link.symlink_to(outside_file)
    internal_link = root / "internal.dll"
    internal_link.symlink_to(target_inside)
    dir_link = root / "linked_dir"
    dir_link.symlink_to(outside_dir)

    fetch = FakeFetch(
        {
            GENSHIN_DEPRECATED: _deprecated_reply(
                ["escape.dll", "internal.dll", "linked_dir/secret.dll"]
            )
        }
    )

    removed = hoyo.prune_deprecated_files("hk4e_global", root, fetch=fetch)

    assert removed == []
    assert escape_link.is_symlink()
    assert internal_link.is_symlink()
    assert dir_link.is_symlink()
    assert outside_file.exists()
    assert target_inside.exists()


def test_prune_never_deletes_directories(tmp_path):
    root = tmp_path / "game"
    non_empty = root / "UnityPlayer.dll"
    non_empty.mkdir(parents=True)
    (non_empty / "child.txt").write_text("hi", encoding="utf-8")
    empty = root / "empty_dir"
    empty.mkdir()

    fetch = FakeFetch({GENSHIN_DEPRECATED: _deprecated_reply(["UnityPlayer.dll", "empty_dir"])})

    removed = hoyo.prune_deprecated_files("hk4e_global", root, fetch=fetch)

    assert removed == []
    assert non_empty.is_dir()
    assert (non_empty / "child.txt").exists()
    assert empty.is_dir()


def test_prune_never_deletes_file_installed_by_new_plan(tmp_path):
    root = tmp_path / "game"
    (root / "GenshinImpact_Data" / "Plugins").mkdir(parents=True)
    (root / "UnityPlayer.dll").write_bytes(b"new-version")
    (root / "GenshinImpact_Data" / "Plugins" / "mihoyonet.dll").write_bytes(b"old")

    fetch = FakeFetch({GENSHIN_DEPRECATED: fx("hoyo_getGameDeprecatedFileConfigs_genshin.json")})

    removed = hoyo.prune_deprecated_files(
        "hk4e_global",
        root,
        protected={"unityplayer.dll"},
        fetch=fetch,
    )

    assert removed == ["GenshinImpact_Data/Plugins/mihoyonet.dll"]
    assert (root / "UnityPlayer.dll").read_bytes() == b"new-version"
    assert not (root / "GenshinImpact_Data" / "Plugins" / "mihoyonet.dll").exists()


def test_prune_protects_files_from_any_sophon_receipt_in_game_root(tmp_path):
    root = tmp_path / "game"
    (root / "GenshinImpact_Data" / "Plugins").mkdir(parents=True)
    state = root / sophon.STATE_DIR
    state.mkdir()
    (state / "sophon-genshin-7.1.0.files").write_text(
        "GenshinImpact.exe\nUnityPlayer.dll\n", encoding="utf-8"
    )
    (state / "sophon-genshin-7.1.0-audio-ja-jp.files").write_text(
        "GenshinImpact_Data/Plugins/mihoyonet.dll\n", encoding="utf-8"
    )
    (root / "UnityPlayer.dll").write_bytes(b"still-shipped")
    (root / "GenshinImpact_Data" / "Plugins" / "mihoyonet.dll").write_bytes(b"owned-by-other-pack")
    (root / "mhyprot2.Sys").write_bytes(b"actually-obsolete")

    fetch = FakeFetch({GENSHIN_DEPRECATED: fx("hoyo_getGameDeprecatedFileConfigs_genshin.json")})

    # Plan's own protected set does NOT list UnityPlayer.dll or mihoyonet.dll,
    # but existing Sophon receipts in the game root do.
    removed = hoyo.prune_deprecated_files(
        "hk4e_global",
        root,
        protected={"GenshinImpact_Data/StreamingAssets/AudioAssets/English(US)/voice.pck"},
        fetch=fetch,
    )

    assert removed == ["mhyprot2.Sys"]
    assert (root / "UnityPlayer.dll").read_bytes() == b"still-shipped"
    assert (root / "GenshinImpact_Data" / "Plugins" / "mihoyonet.dll").exists()
    assert not (root / "mhyprot2.Sys").exists()


@pytest.mark.parametrize("kind", ["bad_utf8", "unsafe_path", "symlink_ledger", "symlink_state"])
def test_prune_skips_all_deletions_and_logs_when_any_receipt_unreadable(tmp_path, kind):
    root = tmp_path / "game"
    root.mkdir()
    (root / "mhyprot2.Sys").write_bytes(b"obsolete")

    if kind == "symlink_state":
        outside_state = tmp_path / "outside_state"
        outside_state.mkdir()
        (root / sophon.STATE_DIR).symlink_to(outside_state)
    else:
        state = root / sophon.STATE_DIR
        state.mkdir()
        ledger = state / "sophon-genshin-7.1.0.files"
        if kind == "bad_utf8":
            ledger.write_bytes(b"\xff\xfeinvalid")
        elif kind == "unsafe_path":
            ledger.write_text("../escape.dll\n", encoding="utf-8")
        elif kind == "symlink_ledger":
            outside = tmp_path / "outside.files"
            outside.write_text("UnityPlayer.dll\n", encoding="utf-8")
            ledger.symlink_to(outside)

    fetch = FakeFetch({GENSHIN_DEPRECATED: fx("hoyo_getGameDeprecatedFileConfigs_genshin.json")})
    logs: list[str] = []

    removed = hoyo.prune_deprecated_files("hk4e_global", root, fetch=fetch, log_line=logs.append)

    assert removed == []
    assert (root / "mhyprot2.Sys").exists()
    assert len(logs) == 1


@pytest.mark.parametrize(
    "bad_fetch",
    [
        lambda url, headers=None: (_ for _ in ()).throw(OSError("network down")),
        FakeFetch({GENSHIN_DEPRECATED: b"not json{"}),
        FakeFetch({GENSHIN_DEPRECATED: b'{"retcode": -1, "message": "boom"}'}),
        FakeFetch(
            {GENSHIN_DEPRECATED: b'{"retcode": 0, "data": {"deprecated_file_configs": "bad"}}'}
        ),
    ],
)
def test_prune_logs_and_moves_on_on_fetch_failure_or_bad_json(tmp_path, bad_fetch):
    root = tmp_path / "game"
    root.mkdir()
    (root / "mhyprot2.Sys").write_bytes(b"old")
    logs: list[str] = []

    removed = hoyo.prune_deprecated_files(
        "hk4e_global", root, fetch=bad_fetch, log_line=logs.append
    )

    assert removed == []
    assert (root / "mhyprot2.Sys").exists()
    assert len(logs) == 1


def _genshin_fetch(
    *,
    deprecated_body: bytes | None = None,
    fail_deprecated: bool = False,
    branches_body: bytes | None = None,
    pre_build_body: bytes | None = None,
):
    routes = {
        GENSHIN_BRANCHES: branches_body or fx("hoyo_getGameBranches_genshin.json"),
        GENSHIN_BUILD: fx("hoyo_getBuild_genshin.json"),
    }
    if pre_build_body is not None:
        routes[GENSHIN_PRE_BUILD] = pre_build_body
    if deprecated_body is not None:
        routes[GENSHIN_DEPRECATED] = deprecated_body

    calls: list[str] = []

    def fetch(url: str, headers=None) -> bytes:
        calls.append(url)
        if url == GENSHIN_DEPRECATED and fail_deprecated:
            raise OSError("network down")
        if url not in routes:
            raise AssertionError(f"unexpected URL: {url}")
        return routes[url]

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def test_voice_only_plan_keeps_unity_player_and_skips_pruning(tmp_path, monkeypatch):
    root = tmp_path / "genshin"
    state = root / sophon.STATE_DIR
    state.mkdir(parents=True)
    # Main game receipt owns UnityPlayer.dll.
    (state / "sophon-genshin-7.1.0.files").write_text(
        "GenshinImpact.exe\nUnityPlayer.dll\n", encoding="utf-8"
    )
    (root / "GenshinImpact.exe").write_bytes(b"exe")
    (root / "UnityPlayer.dll").write_bytes(b"shipped-by-main")
    (root / "mhyprot2.Sys").write_bytes(b"obsolete-but-voice-only-sync")

    fetch = _genshin_fetch(deprecated_body=fx("hoyo_getGameDeprecatedFileConfigs_genshin.json"))
    full_plan = hoyo.resolve("hk4e_global", fetch)
    audio_packages = tuple(pkg for pkg in full_plan.sophon if "-audio-" in pkg.name)
    assert audio_packages
    voice_plan = replace(full_plan, sophon=audio_packages)

    def fake_sync(pkg, dest, **kwargs):
        (dest / sophon.STATE_DIR / f"sophon-{pkg.name}.files").write_text(
            "GenshinImpact_Data/StreamingAssets/AudioAssets/English(US)/voice.pck\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(sophon, "sync_package", fake_sync)

    dd.sync(voice_plan, root)

    assert (root / "UnityPlayer.dll").read_bytes() == b"shipped-by-main"
    assert (root / "mhyprot2.Sys").exists()
    assert GENSHIN_DEPRECATED not in fetch.calls


def test_predownload_plan_does_not_prune_deprecated_files(tmp_path, monkeypatch):
    root = tmp_path / "genshin"
    root.mkdir()
    (root / "mhyprot2.Sys").write_bytes(b"keep-during-predownload")

    branches = json.loads(fx("hoyo_getGameBranches_genshin.json"))
    branches["data"]["game_branches"][0]["pre_download"] = {
        "package_id": "PrePkgId123",
        "branch": "predownload",
        "password": "PrePass456",
        "tag": "7.2.0",
    }
    fetch = _genshin_fetch(
        deprecated_body=fx("hoyo_getGameDeprecatedFileConfigs_genshin.json"),
        branches_body=json.dumps(branches).encode(),
        pre_build_body=fx("hoyo_getBuild_genshin.json"),
    )
    plan = hoyo.resolve_predownload("hk4e_global", fetch)
    assert plan is not None
    assert plan.post_sync is None

    monkeypatch.setattr(sophon, "sync_package", lambda pkg, dest, **kwargs: None)
    monkeypatch.setattr(
        sophon,
        "owned_files",
        lambda pkg, dest: sophon.Ownership(paths=frozenset({"GenshinImpact.exe"}), certain=True),
    )

    dd.sync(plan, root)

    assert (root / "mhyprot2.Sys").exists()
    assert GENSHIN_DEPRECATED not in fetch.calls


def test_directdl_sync_prunes_hoyo_deprecated_files_after_sophon_install(tmp_path, monkeypatch):
    root = tmp_path / "genshin"
    (root / "GenshinImpact_Data" / "Plugins").mkdir(parents=True)
    (root / "mhyprot2.Sys").write_bytes(b"obsolete")
    (root / "UnityPlayer.dll").write_bytes(b"still-in-plan")
    (root / "GenshinImpact.exe").write_bytes(b"exe")

    fetch = _genshin_fetch(deprecated_body=fx("hoyo_getGameDeprecatedFileConfigs_genshin.json"))
    plan = hoyo.resolve("hk4e_global", fetch)

    monkeypatch.setattr(sophon, "sync_package", lambda pkg, dest, **kwargs: None)
    monkeypatch.setattr(
        sophon,
        "owned_files",
        lambda pkg, dest: sophon.Ownership(
            paths=frozenset({"GenshinImpact.exe", "UnityPlayer.dll"}),
            certain=True,
        ),
    )

    events = []
    dd.sync(plan, root, emit=events.append)

    assert not (root / "mhyprot2.Sys").exists()
    assert (root / "UnityPlayer.dll").exists()
    assert (root / "GenshinImpact.exe").exists()
    log_lines = [e.message for e in events if e.kind == "log"]
    assert any("1" in line and "mhyprot2.Sys" in line for line in log_lines)


def test_directdl_sync_does_not_prune_when_sophon_install_fails(tmp_path, monkeypatch):
    root = tmp_path / "genshin"
    root.mkdir()
    (root / "mhyprot2.Sys").write_bytes(b"obsolete")

    fetch = _genshin_fetch(deprecated_body=fx("hoyo_getGameDeprecatedFileConfigs_genshin.json"))
    plan = hoyo.resolve("hk4e_global", fetch)

    def failing_sync(pkg, dest, **kwargs):
        raise sophon.SophonError("download failed")

    monkeypatch.setattr(sophon, "sync_package", failing_sync)

    with pytest.raises(dd.DirectError, match="download failed"):
        dd.sync(plan, root)

    assert GENSHIN_DEPRECATED not in fetch.calls
    assert (root / "mhyprot2.Sys").exists()


def test_directdl_sync_succeeds_even_if_deprecated_fetch_fails(tmp_path, monkeypatch):
    root = tmp_path / "genshin"
    root.mkdir()
    (root / "mhyprot2.Sys").write_bytes(b"obsolete")

    fetch = _genshin_fetch(fail_deprecated=True)
    plan = hoyo.resolve("hk4e_global", fetch)

    monkeypatch.setattr(sophon, "sync_package", lambda pkg, dest, **kwargs: None)
    monkeypatch.setattr(
        sophon,
        "owned_files",
        lambda pkg, dest: sophon.Ownership(paths=frozenset({"GenshinImpact.exe"}), certain=True),
    )

    events = []
    summary = dd.sync(plan, root, emit=events.append)

    assert summary["downloaded"] == len(plan.sophon)
    assert (root / "mhyprot2.Sys").exists()
    log_lines = [e.message for e in events if e.kind == "log"]
    assert any("obsolete" in line.lower() for line in log_lines)
