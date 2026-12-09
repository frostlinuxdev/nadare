# SPDX-License-Identifier: GPL-3.0-or-later
"""#2080: GFL2 downloads one voice language, not all three.

``Version.txt`` lists shared CriWare sound effects and music, plus the three voice packs whose
``.gf`` archives start with ``CN``/``JP``/``KR`` (as Sunborn's own launcher filters them). The
plan keeps the chosen language and every shared file; the loose-file ledger removes the pack a
language switch leaves behind, and a switch back downloads it again.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.core import directdl as dd
from nadare.core.sources import gfl2

FIX = Path(__file__).parent / "fixtures" / "catalog"
CDN = "https://gf2-us-cdn.sunborngame.com/prod/"
FLEX = "https://gf2-launcher-us.sunborngame.com/flexible_config"
VERSION_URL = CDN + "AssetBundles_Windows/28279/Version.txt"
DATA = "GF2_Exilium_Data/LocalCache/Data/AssetBundles_Windows/"
HAO_CDN = "https://gf2-intl-cdn.17996cdn.com/prod/"
HAO_FLEX = "https://gf2-launcher-intl.haoplay.com/flexible_config"
HAO_VERSION = HAO_CDN + "AssetBundles_Windows/28279/Version.txt"

#: The shared CriWare archives (no voice prefix) and the rest of the manifest.
SHARED = {
    "00180efdc6f13201f5c033e8e3c40ec9.gf",
    "0023e1ee14600f4179bea674d02f29d0.gf",
}
REST = {
    "f7e86185b503ada5a7d0b40b3cd767f8.bundle",
    "a48ead9233c66b594bf789b4af857bac.bundle",
    "catalog_main_29764.bin",
    "catalog_main_29764.hash",
    "catalog_main_29764.cfg",
}
VOICE = {
    "cn": {"CN0049593c76866c4c712735e15eb0f8f3.gf", "CN008ffae3fe0ea705a7044847238bf47f.gf"},
    "jp": {"JP000ce55e1d1c843eb569a43f20446e6d.gf", "JP0035d04770a2887629dfdbb3261736e3.gf"},
    "kr": {"KR006f73c326069234b4d38c9821b88cdb.gf", "KR007b0f3a7c8384e5237ff73f340b0f09.gf"},
}


def _manifest() -> bytes:
    return (FIX / "gfl2_voice_Version.txt").read_bytes()


def _fetch(manifest: bytes | None = None):
    routes = {
        FLEX: (FIX / "gfl2_flexible_config.json").read_bytes(),
        VERSION_URL: _manifest() if manifest is None else manifest,
    }

    def fetch(url, headers=None):
        return routes[url]

    return fetch


def _haoplay_fetch(manifest: bytes | None = None):
    routes = {
        HAO_FLEX: (FIX / "gfl2_haoplay_flexible_config.json").read_bytes(),
        HAO_VERSION: _manifest() if manifest is None else manifest,
    }

    def fetch(url, headers=None):
        return routes[url]

    return fetch


def _names(plan: dd.Plan) -> set[str]:
    loose = {f.path.rsplit("/", 1)[-1] for f in plan.files}
    gf = {
        a.source.path.rsplit("/", 1)[-1]
        for a in plan.archives
        if a.source.path.lower().endswith(".gf")
    }
    return loose | gf


# ---- one language per plan ---------------------------------------------------------------
def test_the_default_plan_keeps_the_japanese_voice_and_every_shared_file():
    names = _names(gfl2.resolve(_fetch()))
    assert VOICE["jp"] <= names
    assert VOICE["cn"].isdisjoint(names)
    assert VOICE["kr"].isdisjoint(names)
    assert SHARED <= names
    assert REST <= names


@pytest.mark.parametrize("voice", ["cn", "jp", "kr"])
def test_each_voice_language_keeps_only_its_own_pack(voice):
    names = _names(gfl2.resolve(_fetch(), voice=voice))
    for language, files in VOICE.items():
        if language == voice:
            assert files <= names
        else:
            assert files.isdisjoint(names)
    assert SHARED <= names


@pytest.mark.parametrize("voice", ["CN", " Kr ", "jp"])
def test_the_setting_is_read_without_case_or_spaces(voice):
    names = _names(gfl2.resolve(_fetch(), voice=voice))
    chosen = {"CN": "cn", " Kr ": "kr", "jp": "jp"}[voice]
    assert VOICE[chosen] <= names
    for language, files in VOICE.items():
        if language != chosen:
            assert files.isdisjoint(names)


# ---- fallbacks: an unusable setting keeps the old behaviour ------------------------------
@pytest.mark.parametrize("voice", ["", "none", "de", "klingon"])
def test_an_unknown_voice_setting_downloads_every_language(voice):
    names = _names(gfl2.resolve(_fetch(), voice=voice))
    for files in VOICE.values():
        assert files <= names
    assert SHARED <= names


def test_a_language_the_manifest_no_longer_lists_keeps_every_language():
    without_kr = b"\n".join(line for line in _manifest().splitlines() if b"/KR" not in line)
    names = _names(gfl2.resolve(_fetch(without_kr), voice="kr"))
    assert VOICE["cn"] <= names and VOICE["jp"] <= names  # cannot honour the choice: keep all


# ---- the nearest neighbouring cases ------------------------------------------------------
def test_the_manifest_is_still_written_whole_and_a_client_only_plan_lists_nothing():
    manifest = _manifest()
    plan = gfl2.resolve(_fetch(), voice="cn")
    (version_d,) = [f for f in plan.files if f.path.endswith("Version_D.txt")]
    assert version_d.size == len(manifest)
    assert version_d.md5 == hashlib.md5(manifest).hexdigest()

    client = gfl2.resolve(_fetch(), voice="cn", client_only=True)
    assert client.files == ()
    assert client.archives[0].source.url == CDN + "package/PCClient/2.7.4330/GF2_Exilium_Origin.zip"


def test_the_haoplay_build_uses_the_same_voice_choice():
    plan = gfl2.resolve_haoplay(_haoplay_fetch(), voice="kr")
    names = _names(plan)
    assert VOICE["kr"] <= names
    assert VOICE["cn"].isdisjoint(names) and VOICE["jp"].isdisjoint(names)
    assert all(f.url.startswith(HAO_CDN) for f in plan.files)


# ---- the profile setting -----------------------------------------------------------------
def test_the_settings_page_offers_a_visible_voice_choice():
    from nadare.backends import direct

    option = next(o for o in direct.Gfl2Backend.options if o.key == "gfl2_voice")
    assert option.kind == "choice" and not option.advanced
    assert option.default == "jp"
    assert [value for _label, value in option.choices] == ["cn", "jp", "kr", "all"]


def test_the_backend_passes_the_profiles_voice_to_the_plan(tmp_path):
    from nadare.backends import direct

    unset = direct.Gfl2Backend(make_context(tmp_path, "direct-gfl2", {}))
    assert unset.plan_kwargs() == {"voice": "jp"}

    korean = direct.Gfl2Backend(
        make_context(tmp_path / "b", "direct-gfl2", {"gfl2_voice": "kr"})
    )
    assert korean.plan_kwargs() == {"voice": "kr"}

    haoplay = direct.Gfl2HaoplayBackend(
        make_context(tmp_path / "c", "direct-gfl2-haoplay", {"gfl2_voice": "cn"})
    )
    assert haoplay.plan_kwargs() == {"voice": "cn"}


def test_an_existing_install_without_a_choice_keeps_every_voice(tmp_path, monkeypatch):
    """Players who installed before #2080 keep their voice until they pick one."""
    from nadare.backends import direct

    old = direct.Gfl2Backend(make_context(tmp_path, "direct-gfl2", {}))
    monkeypatch.setattr(old, "_read_version_file", lambda: {"version": "1.0"})
    assert old.plan_kwargs() == {"voice": "all"}
    assert gfl2.voice_of("all") == ""

    chosen = direct.Gfl2Backend(make_context(tmp_path / "b", "direct-gfl2", {"gfl2_voice": "kr"}))
    monkeypatch.setattr(chosen, "_read_version_file", lambda: {"version": "1.0"})
    assert chosen.plan_kwargs() == {"voice": "kr"}


def test_option_default_matches_plan_for_old_and_new_installs(tmp_path, monkeypatch):
    """#2080 follow-up: option_default reports 'all' on existing installs and 'jp' on fresh ones."""
    from nadare.backends import direct

    voice_opt = next(o for o in direct.Gfl2Backend.options if o.key == "gfl2_voice")
    other_opt = next(o for o in direct.Gfl2Backend.options if o.key != "gfl2_voice")

    fresh = direct.Gfl2Backend(make_context(tmp_path / "fresh", "direct-gfl2", {}))
    assert fresh.option_default(voice_opt) == "jp"
    assert fresh.option_default(voice_opt) == fresh.plan_kwargs()["voice"]
    assert fresh.option_default(other_opt) == other_opt.default

    old = direct.Gfl2Backend(make_context(tmp_path / "old", "direct-gfl2", {}))
    monkeypatch.setattr(old, "_read_version_file", lambda: {"version": "1.0"})
    assert old.option_default(voice_opt) == "all"
    assert old.option_default(voice_opt) == old.plan_kwargs()["voice"]
    assert old.option_default(other_opt) == other_opt.default

    old_hao = direct.Gfl2HaoplayBackend(
        make_context(tmp_path / "hao", "direct-gfl2-haoplay", {})
    )
    monkeypatch.setattr(old_hao, "_read_version_file", lambda: {"version": "1.0"})
    assert old_hao.option_default(voice_opt) == "all"
    assert old_hao.option_default(voice_opt) == old_hao.plan_kwargs()["voice"]


# ---- switching language: the loose-file ledger must not fight the switch -----------------
@pytest.fixture
def serve():
    made = []

    def make(objects):
        server = Server(objects)
        made.append(server)
        return server

    yield make
    for server in made:
        server.close()


def _body(path: str) -> bytes:
    return ("body:" + path).encode()


def _gf_member(name: str) -> str:
    return f"Assets/ArtsResource/Audio/CriWare/{name}.awb"


def _gf_zip(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo(_gf_member(name), date_time=(2026, 1, 1, 0, 0, 0))
        zf.writestr(info, _body(name))
    return buf.getvalue()


def _served_plan(server, plan: dd.Plan) -> dd.Plan:
    """``plan`` with every URL pointed at the local server (the path set stays the plan's)."""
    files = tuple(
        dd.RemoteFile(
            f.path,
            server.url + "/" + f.path,
            len(_body(f.path)),
            md5=hashlib.md5(_body(f.path)).hexdigest(),
        )
        for f in plan.files
    )
    archives = tuple(
        dd.Archive(
            name=a.name,
            source=dd.RemoteFile(
                a.source.path,
                server.url + "/" + a.name,
                len(_gf_zip(a.source.path)),
                md5=hashlib.md5(_gf_zip(a.source.path)).hexdigest(),
            ),
            unwrap=a.unwrap,
            dest_prefix=a.dest_prefix,
        )
        for a in plan.archives
        if a.source.path.lower().endswith(".gf")
    )
    return dd.Plan(
        plan.game_tag, plan.version, files=files, archives=archives, prune_files=plan.prune_files
    )


def _serve_all(serve, *plans):
    objects = {"/" + f.path: _body(f.path) for plan in plans for f in plan.files}
    for plan in plans:
        for a in plan.archives:
            if a.source.path.lower().endswith(".gf"):
                objects["/" + a.name] = _gf_zip(a.source.path)
    return serve(objects)


def _jp_member(name: str = "JP000ce55e1d1c843eb569a43f20446e6d.gf") -> str:
    return DATA + _gf_member(name)


def _cn_member(name: str = "CN0049593c76866c4c712735e15eb0f8f3.gf") -> str:
    return DATA + _gf_member(name)


def test_switching_language_replaces_the_old_pack_and_keeps_the_shared_files(serve, tmp_path):
    japanese = gfl2.resolve(_fetch(), voice="jp")
    chinese = gfl2.resolve(_fetch(), voice="cn")
    server = _serve_all(serve, japanese, chinese)

    dd.sync(_served_plan(server, japanese), tmp_path, workers=1)
    assert (tmp_path / _jp_member()).is_file()

    dd.sync(_served_plan(server, chinese), tmp_path, workers=1)
    assert (tmp_path / _cn_member()).is_file()
    assert not (tmp_path / _jp_member()).exists()
    assert (tmp_path / (DATA + _gf_member("00180efdc6f13201f5c033e8e3c40ec9.gf"))).is_file()

    state = tmp_path / dd.STATE_DIR
    assert (state / (DATA + "CN0049593c76866c4c712735e15eb0f8f3.gf.done")).is_file()
    assert not (state / (DATA + "JP000ce55e1d1c843eb569a43f20446e6d.gf.done")).exists()


def test_switching_back_downloads_the_language_again(serve, tmp_path):
    japanese = gfl2.resolve(_fetch(), voice="jp")
    chinese = gfl2.resolve(_fetch(), voice="cn")
    server = _serve_all(serve, japanese, chinese)

    dd.sync(_served_plan(server, japanese), tmp_path, workers=1)
    dd.sync(_served_plan(server, chinese), tmp_path, workers=1)
    dd.sync(_served_plan(server, japanese), tmp_path, workers=1)

    assert (tmp_path / _jp_member()).is_file()
    assert not (tmp_path / _cn_member()).exists()


def test_gf_zip_fixture_is_deterministic_across_clock_ticks(monkeypatch):
    """_gf_zip must produce identical bytes/MD5 across 2-second ZIP timestamp ticks (#2125)."""
    now = [1_700_000_000.0]
    monkeypatch.setattr(zipfile.time, "time", lambda: now[0])
    first = _gf_zip("00180efdc6f13201f5c033e8e3c40ec9.gf")
    now[0] += 2.0
    second = _gf_zip("00180efdc6f13201f5c033e8e3c40ec9.gf")
    assert first == second
