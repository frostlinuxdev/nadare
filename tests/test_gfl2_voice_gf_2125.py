# SPDX-License-Identifier: GPL-3.0-or-later
"""#2125: GFL2 voice and shared .gf archives are extracted and AvgVoiceKey is written.

Sunborn's launcher downloads each ``.gf`` archive (a ZIP whose members sit under
``Assets/ArtsResource/Audio/CriWare/...``), extracts it into ``AssetBundles_Windows/``,
removes the ``.gf`` archive, and records ``AvgVoiceKey`` in ``GameConfig.cfg``.
"""

from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends import direct
from nadare.core import directdl as dd
from nadare.core.sources import gfl2

FIX = Path(__file__).parent / "fixtures" / "catalog"
CDN = "https://gf2-us-cdn.sunborngame.com/prod/"
FLEX = "https://gf2-launcher-us.sunborngame.com/flexible_config"
VERSION_URL = CDN + "AssetBundles_Windows/28279/Version.txt"
HAO_CDN = "https://gf2-intl-cdn.17996cdn.com/prod/"
HAO_FLEX = "https://gf2-launcher-intl.haoplay.com/flexible_config"
HAO_VERSION = HAO_CDN + "AssetBundles_Windows/28279/Version.txt"
DATA_DIR = "GF2_Exilium_Data/LocalCache/Data/"
BUNDLES_DIR = DATA_DIR + "AssetBundles_Windows/"
GAME_CONFIG = DATA_DIR + "GameConfig.cfg"


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in entries.items():
            zf.writestr(name, payload)
    return buf.getvalue()


def _make_symlink_zip(link_name: str, target: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo(link_name)
        info.create_system = 3  # Unix
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, target.encode("utf-8"))
    return buf.getvalue()


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _fetch(manifest: bytes | None = None):
    routes = {
        FLEX: (FIX / "gfl2_flexible_config.json").read_bytes(),
        VERSION_URL: (FIX / "gfl2_voice_Version.txt").read_bytes()
        if manifest is None
        else manifest,
    }

    def fetch(url, headers=None):
        return routes[url]

    return fetch


def _haoplay_fetch():
    routes = {
        HAO_FLEX: (FIX / "gfl2_haoplay_flexible_config.json").read_bytes(),
        HAO_VERSION: (FIX / "gfl2_voice_Version.txt").read_bytes(),
    }

    def fetch(url, headers=None):
        return routes[url]

    return fetch


@pytest.fixture
def serve():
    made = []

    def make(objects: dict[str, bytes]):
        server = Server(objects)
        made.append(server)
        return server

    yield make
    for server in made:
        server.close()


def _build_gf_plan(
    server: Server,
    archives_map: dict[str, bytes],
    *,
    version: str = "3.0.5400.15383.29764+client-3.0.5400",
    loose_files: dict[str, bytes] | None = None,
) -> dd.Plan:
    archives = tuple(
        dd.Archive(
            name=dd.safe_relative_path(BUNDLES_DIR + name),
            source=dd.RemoteFile(
                path=dd.safe_relative_path(name),
                url=server.url + "/" + name,
                size=len(blob),
                md5=_md5(blob),
            ),
            unwrap=("zip",),
            dest_prefix=BUNDLES_DIR,
        )
        for name, blob in archives_map.items()
    )
    files = tuple(
        dd.RemoteFile(
            path=dd.safe_relative_path(rel),
            url=server.url + "/" + rel,
            size=len(blob),
            md5=_md5(blob),
        )
        for rel, blob in (loose_files or {}).items()
    )
    return dd.Plan(
        game_tag="gfl2",
        version=version,
        files=files,
        archives=archives,
        exe="GF2_Exilium.exe",
        prune_files=True,
    )


# ---- plan construction -------------------------------------------------------------------
def test_gf_rows_become_zip_archives_with_bundles_dest_prefix():
    plan = gfl2.resolve(_fetch(), voice="jp")
    assert plan.archives[0].name == gfl2.ARCHIVE_NAME
    assert plan.archives[0].dest_prefix == ""

    gf_archives = plan.archives[1:]
    gf_names = {a.source.path for a in gf_archives}
    assert gf_names == {
        "00180efdc6f13201f5c033e8e3c40ec9.gf",
        "0023e1ee14600f4179bea674d02f29d0.gf",
        "JP000ce55e1d1c843eb569a43f20446e6d.gf",
        "JP0035d04770a2887629dfdbb3261736e3.gf",
    }
    for arc in gf_archives:
        assert arc.unwrap == ("zip",)
        assert arc.dest_prefix == BUNDLES_DIR
        assert arc.name == BUNDLES_DIR + arc.source.path
        assert arc.source.md5
        assert arc.source.size and arc.source.size > 0
        assert not arc.stream

    # Loose files hold the non-.gf assets and Version_D.txt, never .gf files.
    assert not any(f.path.lower().endswith(".gf") for f in plan.files)
    assert any(f.path.endswith(".bundle") for f in plan.files)
    assert any(f.path == DATA_DIR + "Version_D.txt" for f in plan.files)


def test_haoplay_plan_also_unwraps_gf_archives():
    plan = gfl2.resolve_haoplay(_haoplay_fetch(), voice="kr")
    gf_archives = [a for a in plan.archives if a.source.path.endswith(".gf")]
    assert {a.source.path for a in gf_archives} == {
        "00180efdc6f13201f5c033e8e3c40ec9.gf",
        "0023e1ee14600f4179bea674d02f29d0.gf",
        "KR006f73c326069234b4d38c9821b88cdb.gf",
        "KR007b0f3a7c8384e5237ff73f340b0f09.gf",
    }
    assert all(a.dest_prefix == BUNDLES_DIR for a in gf_archives)
    assert all(a.source.url.startswith(HAO_CDN) for a in gf_archives)


# ---- extraction, .gf removal, verify, repair, prune --------------------------------------
def test_gf_sync_extracts_to_launcher_paths_and_removes_archive(serve, tmp_path):
    jp_zip = _make_zip(
        {
            "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb": b"AWB-JP-1",
            "Assets/ArtsResource/Audio/CriWare/JP/voice_01.acb": b"ACB-JP-1",
        }
    )
    sfx_zip = _make_zip(
        {
            "Assets/ArtsResource/Audio/CriWare/SFX/ui_click.awb": b"AWB-SFX",
        }
    )
    server = serve({"/JP0001.gf": jp_zip, "/001800.gf": sfx_zip})
    plan = _build_gf_plan(server, {"JP0001.gf": jp_zip, "001800.gf": sfx_zip})

    summary = dd.sync(plan, tmp_path, workers=1)
    assert summary["downloaded"] == 2

    awb = tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb"
    acb = tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/JP/voice_01.acb"
    sfx = tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/SFX/ui_click.awb"
    assert awb.read_bytes() == b"AWB-JP-1"
    assert acb.read_bytes() == b"ACB-JP-1"
    assert sfx.read_bytes() == b"AWB-SFX"

    # The .gf archives themselves are removed after extraction, matching the launcher.
    assert not (tmp_path / BUNDLES_DIR / "JP0001.gf").exists()
    assert not (tmp_path / BUNDLES_DIR / "001800.gf").exists()
    assert not (tmp_path / dd.DL_DIR / "JP0001.gf").exists()
    assert not (tmp_path / dd.DL_DIR / "001800.gf").exists()

    # The .done receipt records the extracted members at their install-root-relative paths.
    done = json.loads((tmp_path / dd.STATE_DIR / (BUNDLES_DIR + "JP0001.gf.done")).read_text())
    assert set(done["members"]) == {
        BUNDLES_DIR + "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb",
        BUNDLES_DIR + "Assets/ArtsResource/Audio/CriWare/JP/voice_01.acb",
    }

    # Re-sync is a no-op and prune does not delete extracted members.
    again = dd.sync(plan, tmp_path, workers=1)
    assert again["downloaded"] == 0
    assert awb.is_file() and acb.is_file() and sfx.is_file()


def test_missing_or_corrupt_extracted_member_is_repaired(serve, tmp_path):
    jp_zip = _make_zip(
        {
            "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb": b"AWB-JP-1",
            "Assets/ArtsResource/Audio/CriWare/JP/voice_01.acb": b"ACB-JP-1",
        }
    )
    server = serve({"/JP0001.gf": jp_zip})
    plan = _build_gf_plan(server, {"JP0001.gf": jp_zip})
    dd.sync(plan, tmp_path, workers=1)

    awb = tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb"
    awb.unlink()
    assert dd.plan_missing(plan, tmp_path) == ([], list(plan.archives))

    repaired = dd.sync(plan, tmp_path, workers=1)
    assert repaired["downloaded"] == 1
    assert awb.read_bytes() == b"AWB-JP-1"

    # Same-size corruption is caught by verify=True and repaired.
    awb.write_bytes(b"CORRUPT!")
    assert dd.plan_missing(plan, tmp_path, verify=True) == ([], list(plan.archives))
    repaired2 = dd.sync(plan, tmp_path, workers=1, verify=True)
    assert repaired2["downloaded"] == 1
    assert awb.read_bytes() == b"AWB-JP-1"


def test_switching_voice_prunes_old_extracted_members_and_keeps_shared(serve, tmp_path):
    jp_zip = _make_zip({"Assets/ArtsResource/Audio/CriWare/JP/v.awb": b"JP-VOICE"})
    cn_zip = _make_zip({"Assets/ArtsResource/Audio/CriWare/CN/v.awb": b"CN-VOICE"})
    sfx_zip = _make_zip({"Assets/ArtsResource/Audio/CriWare/SFX/bgm.awb": b"BGM"})
    server = serve({"/JP0001.gf": jp_zip, "/CN0001.gf": cn_zip, "/001800.gf": sfx_zip})

    jp_plan = _build_gf_plan(server, {"JP0001.gf": jp_zip, "001800.gf": sfx_zip})
    cn_plan = _build_gf_plan(server, {"CN0001.gf": cn_zip, "001800.gf": sfx_zip})

    dd.sync(jp_plan, tmp_path, workers=1)
    jp_awb = tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/JP/v.awb"
    cn_awb = tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/CN/v.awb"
    sfx_awb = tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/SFX/bgm.awb"
    assert jp_awb.is_file() and sfx_awb.is_file()

    dd.sync(cn_plan, tmp_path, workers=1)
    assert cn_awb.read_bytes() == b"CN-VOICE"
    assert sfx_awb.read_bytes() == b"BGM"
    assert not jp_awb.exists()
    assert not (tmp_path / dd.STATE_DIR / (BUNDLES_DIR + "JP0001.gf.done")).exists()


def test_unchanged_gf_archive_is_reused_across_version_bump(serve, tmp_path):
    jp_zip = _make_zip({"Assets/ArtsResource/Audio/CriWare/JP/v.awb": b"JP-VOICE"})
    server = serve({"/JP0001.gf": jp_zip})
    v1 = _build_gf_plan(server, {"JP0001.gf": jp_zip}, version="3.0.1.100+client-3.0.1")
    v2 = _build_gf_plan(server, {"JP0001.gf": jp_zip}, version="3.0.1.101+client-3.0.1")

    dd.sync(v1, tmp_path, workers=1)
    assert dd.plan_missing(v2, tmp_path, verify=True) == ([], [])
    summary = dd.sync(v2, tmp_path, workers=1)
    assert summary["downloaded"] == 0


# ---- zip safety --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_member",
    [
        "../escape.txt",
        "Assets/../../escape.txt",
        "/etc/passwd",
        "/escape.txt",
    ],
)
def test_gf_zip_traversal_and_absolute_paths_are_rejected(serve, tmp_path, bad_member):
    bad_zip = _make_zip({bad_member: b"pwned"})
    server = serve({"/JPbad.gf": bad_zip})
    plan = _build_gf_plan(server, {"JPbad.gf": bad_zip})

    with pytest.raises(dd.DirectError):
        dd.sync(plan, tmp_path, workers=1)

    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / DATA_DIR / "escape.txt").exists()


def test_gf_zip_symlink_member_is_rejected(serve, tmp_path):
    bad_zip = _make_symlink_zip("Assets/ArtsResource/Audio/CriWare/link.awb", "/etc/passwd")
    server = serve({"/JPlink.gf": bad_zip})
    plan = _build_gf_plan(server, {"JPlink.gf": bad_zip})

    with pytest.raises(dd.DirectError, match="symlink"):
        dd.sync(plan, tmp_path, workers=1)

    assert not (tmp_path / BUNDLES_DIR / "Assets/ArtsResource/Audio/CriWare/link.awb").exists()


def test_unsafe_dest_prefix_is_rejected(tmp_path):
    arc = dd.Archive(
        name="JPok.gf",
        source=dd.RemoteFile("JPok.gf", "https://example.invalid/JPok.gf", 4, md5="0" * 32),
        unwrap=("zip",),
        dest_prefix="../outside/",
    )
    with pytest.raises(dd.DirectError):
        dd._validate_plan(dd.Plan("gfl2", "1.0", archives=(arc,)))

    non_zip = dd.Archive(
        name="JPok.7z",
        source=dd.RemoteFile("JPok.7z", "https://example.invalid/JPok.7z", 4, md5="0" * 32),
        unwrap=("7z",),
        dest_prefix=BUNDLES_DIR,
    )
    with pytest.raises(dd.DirectError, match="dest_prefix"):
        dd._validate_plan(dd.Plan("gfl2", "1.0", archives=(non_zip,)))


# ---- AvgVoiceKey in GameConfig.cfg -------------------------------------------------------
@pytest.mark.parametrize(("voice", "expected"), [("cn", "0"), ("jp", "1"), ("kr", "2")])
def test_write_voice_config_creates_game_config_with_avg_voice_key(tmp_path, voice, expected):
    assert gfl2.write_voice_config(tmp_path, voice) is True
    cfg = tmp_path / GAME_CONFIG
    assert cfg.read_text(encoding="utf-8") == f"AvgVoiceKey:{expected}\n"


def test_write_voice_config_preserves_other_keys_format_and_updates_in_place(tmp_path):
    cfg = tmp_path / GAME_CONFIG
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(
        b"CacheResVersion:3.0.5400.15383.29764\r\n"
        b"ClientPath:C:\\Games\\GF2\\GF2_Exilium.exe\r\n"
        b"LogLevel:2\r\n"
    )

    assert gfl2.write_voice_config(tmp_path, "kr") is True
    assert cfg.read_bytes() == (
        b"CacheResVersion:3.0.5400.15383.29764\r\n"
        b"ClientPath:C:\\Games\\GF2\\GF2_Exilium.exe\r\n"
        b"LogLevel:2\r\n"
        b"AvgVoiceKey:2\r\n"
    )

    # Updating an existing key replaces it in place without duplicating it.
    assert gfl2.write_voice_config(tmp_path, "CN") is True
    assert cfg.read_bytes() == (
        b"CacheResVersion:3.0.5400.15383.29764\r\n"
        b"ClientPath:C:\\Games\\GF2\\GF2_Exilium.exe\r\n"
        b"LogLevel:2\r\n"
        b"AvgVoiceKey:0\r\n"
    )


@pytest.mark.parametrize("voice", ["all", "", "unknown"])
def test_write_voice_config_skips_when_no_single_language_is_chosen(tmp_path, voice):
    assert gfl2.write_voice_config(tmp_path, voice) is False
    assert not (tmp_path / GAME_CONFIG).exists()


def test_write_voice_config_refuses_symlink(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    cfg = tmp_path / GAME_CONFIG
    cfg.parent.mkdir(parents=True)
    cfg.symlink_to(outside)

    with pytest.raises(dd.DirectError):
        gfl2.write_voice_config(tmp_path, "jp")
    assert outside.read_text(encoding="utf-8") == "keep"


def test_gfl2_backend_sync_writes_avg_voice_key_for_default_and_chosen_voice(tmp_path, monkeypatch):
    def fake_super_sync(self):
        # Simulate DirectBackend._sync_direct writing the version file during sync.
        self.install_dir().mkdir(parents=True, exist_ok=True)
        self._write_version_file("1.0", self.game_tag)
        return {"downloaded": 1, "skipped": 0}

    monkeypatch.setattr(direct.DirectBackend, "_sync_direct", fake_super_sync)

    # Fresh install with no explicit setting uses default (jp -> 1), even though
    # super()._sync_direct() creates the version file before returning.
    fresh = direct.Gfl2Backend(make_context(tmp_path / "fresh", "direct-gfl2", {}))
    monkeypatch.setattr(fresh, "install_dir", lambda: tmp_path / "install-fresh")
    fresh._sync_direct()
    assert (fresh.install_dir() / GAME_CONFIG).read_text(encoding="utf-8") == "AvgVoiceKey:1\n"

    # Explicit choice on Haoplay build writes that choice (cn -> 0).
    hao = direct.Gfl2HaoplayBackend(
        make_context(tmp_path / "hao", "direct-gfl2-haoplay", {"gfl2_voice": "cn"})
    )
    monkeypatch.setattr(hao, "install_dir", lambda: tmp_path / "install-hao")
    hao._sync_direct()
    assert (hao.install_dir() / GAME_CONFIG).read_text(encoding="utf-8") == "AvgVoiceKey:0\n"

    # Pre-#2080 install (version file already present, no gfl2_voice) leaves config alone.
    legacy = direct.Gfl2Backend(make_context(tmp_path / "legacy", "direct-gfl2", {}))
    monkeypatch.setattr(legacy, "install_dir", lambda: tmp_path / "install-legacy")
    legacy.install_dir().mkdir(parents=True, exist_ok=True)
    legacy._write_version_file("0.9", legacy.game_tag)
    legacy._sync_direct()
    assert not (legacy.install_dir() / GAME_CONFIG).exists()


def test_a_voice_setting_that_cannot_be_written_does_not_fail_the_finished_update(
    tmp_path, monkeypatch
):
    """The download is done and kept; only the voice line is reported (#2260)."""
    from _backend_helpers import make_context

    from nadare.backends import direct, direct_gfl2
    from nadare.core.events import Event

    backend = direct_gfl2.Gfl2Backend(make_context(tmp_path, "direct-gfl2", {"gfl2_voice": "en"}))
    events: list[Event] = []
    backend.ctx.emit = events.append
    monkeypatch.setattr(direct.DirectBackend, "_sync_direct", lambda self: {"done": True})

    def read_only(*a, **kw):
        raise PermissionError("read-only")

    monkeypatch.setattr(direct_gfl2.gfl2, "write_voice_config", read_only)
    assert backend._sync_direct() == {"done": True}
    assert any("voice" in e.message for e in events if e.kind == "log")


# ---- #2265: upgrading a pre-#2125 install with raw .gf files on disk ---------------------
def test_existing_raw_gf_files_are_unpacked_locally_without_fetching(serve, tmp_path):
    """#2265: verified raw .gf files on disk are unpacked locally instead of re-downloaded."""
    jp_zip = _make_zip(
        {"Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb": b"AWB-JP-1"}
    )
    sfx_zip = _make_zip(
        {"Assets/ArtsResource/Audio/CriWare/SFX/ui_click.awb": b"AWB-SFX"}
    )
    server = serve({"/JP0001.gf": jp_zip, "/001800.gf": sfx_zip})

    # Pre-#2125 layout: raw .gf files stored directly under AssetBundles_Windows/ with ledger.
    bundles = tmp_path / BUNDLES_DIR
    bundles.mkdir(parents=True)
    (bundles / "JP0001.gf").write_bytes(jp_zip)
    (bundles / "001800.gf").write_bytes(sfx_zip)
    (tmp_path / dd.STATE_DIR).mkdir(parents=True)
    (tmp_path / dd.STATE_DIR / "files-gfl2.json").write_text(
        json.dumps(
            {
                "game": "gfl2",
                "version": "2.7.4330",
                "files": {
                    BUNDLES_DIR + "JP0001.gf": {"size": len(jp_zip), "md5": _md5(jp_zip)},
                    BUNDLES_DIR + "001800.gf": {"size": len(sfx_zip), "md5": _md5(sfx_zip)},
                },
            }
        )
    )

    # Multi-archive pipeline (>1 archive).
    plan = _build_gf_plan(server, {"JP0001.gf": jp_zip, "001800.gf": sfx_zip})
    summary = dd.sync(plan, tmp_path, workers=1)
    assert summary.fetched_bytes == 0
    assert server.requests == []
    assert server.bytes_served == 0
    assert (
        bundles / "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb"
    ).read_bytes() == b"AWB-JP-1"
    assert (
        bundles / "Assets/ArtsResource/Audio/CriWare/SFX/ui_click.awb"
    ).read_bytes() == b"AWB-SFX"
    assert not (bundles / "JP0001.gf").exists()
    assert not (bundles / "001800.gf").exists()
    assert dd.plan_missing(plan, tmp_path, verify=True) == ([], [])

    # Single-archive path (1 archive).
    single_dir = tmp_path / "single"
    single_bundles = single_dir / BUNDLES_DIR
    single_bundles.mkdir(parents=True)
    (single_bundles / "JP0001.gf").write_bytes(jp_zip)
    single_plan = _build_gf_plan(server, {"JP0001.gf": jp_zip})
    single_summary = dd.sync(single_plan, single_dir, workers=1)
    assert single_summary.fetched_bytes == 0
    assert server.requests == []
    assert (
        single_bundles / "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb"
    ).read_bytes() == b"AWB-JP-1"
    assert not (single_bundles / "JP0001.gf").exists()
    assert dd.plan_missing(single_plan, single_dir, verify=True) == ([], [])


def test_mismatched_or_symlinked_raw_gf_is_fetched_instead_of_reused(serve, tmp_path):
    """#2265: a wrong-md5, wrong-size, or symlinked raw .gf on disk is never reused locally."""
    good_zip = _make_zip(
        {"Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb": b"AWB-GOOD"}
    )
    stale_zip = _make_zip(
        {"Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb": b"AWB-OLD!"}
    )
    assert len(good_zip) == len(stale_zip)  # same size, different md5
    server = serve({"/JP0001.gf": good_zip})
    plan = _build_gf_plan(server, {"JP0001.gf": good_zip})

    # Same-size, wrong-md5 raw .gf on disk must be fetched from the server.
    bad_md5_dir = tmp_path / "bad-md5"
    bundles = bad_md5_dir / BUNDLES_DIR
    bundles.mkdir(parents=True)
    (bundles / "JP0001.gf").write_bytes(stale_zip)
    summary = dd.sync(plan, bad_md5_dir, workers=1)
    assert summary.fetched_bytes == len(good_zip)
    assert (
        bundles / "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb"
    ).read_bytes() == b"AWB-GOOD"

    # Symlinked raw .gf pointing to the valid bytes outside the install must not be reused.
    outside = tmp_path / "outside.gf"
    outside.write_bytes(good_zip)
    link_dir = tmp_path / "symlink"
    link_bundles = link_dir / BUNDLES_DIR
    link_bundles.mkdir(parents=True)
    (link_bundles / "JP0001.gf").symlink_to(outside)
    summary2 = dd.sync(plan, link_dir, workers=1)
    assert summary2.fetched_bytes == len(good_zip)
    assert outside.is_file()
    assert (
        link_bundles / "Assets/ArtsResource/Audio/CriWare/JP/voice_01.awb"
    ).read_bytes() == b"AWB-GOOD"


def test_voice_config_keeps_file_permissions(tmp_path):
    cfg = tmp_path / gfl2.GAME_CONFIG_PATH
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_bytes(b"")
    cfg.chmod(0o640)
    assert gfl2.write_voice_config(tmp_path, "jp")
    assert cfg.stat().st_mode & 0o777 == 0o640
