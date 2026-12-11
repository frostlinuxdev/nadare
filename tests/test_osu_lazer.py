# SPDX-License-Identifier: GPL-3.0-or-later
"""osu!(lazer) as a native Linux game: the official AppImage (L1).

osu!(lazer) ships its own Linux AppImage and updates itself, so Nadare downloads one file,
checks the checksum GitHub publishes for it, makes it executable and starts it directly.
No Wine, no prefix, no Sandbox. The Store and the Add Game wizard offer it (#2127).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import stat
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server
from _squashfs_helpers import FIRST, NEXT, fake_appimage

from nadare.core import backends, download, removal, squashfs, storecatalog
from nadare.core import directkinds as dk
from nadare.core.backends import BackendError
from nadare.core.download import IntegrityError
from nadare.core.events import Cancelled
from nadare.core.sources import osu as osu_source
from nadare.gui import add_game

FIXTURES = Path(__file__).parent / "fixtures"
RELEASES = FIXTURES / "osu_releases.json"
STABLE = "2026.1117.0-lazer"
STABLE_SHA = "4ebbcb5b581c036f16785500af5c8d13ad1e6d93196fd36be8f245c2a0ea1d2d"
STABLE_SIZE = 191367672
STABLE_URL = f"https://github.com/ppy/osu/releases/download/{STABLE}/osu.AppImage"


def _document() -> list:
    return json.loads(RELEASES.read_text(encoding="utf-8"))


def _release(**overrides):
    values = {
        "version": STABLE,
        "url": STABLE_URL,
        "size": STABLE_SIZE,
        "sha256": STABLE_SHA,
    }
    values.update(overrides)
    return osu_source.Release(**values)


# ------------------------------------------------------------------ the release lookup
def test_the_recorded_answer_names_the_stable_lazer_release():
    release = osu_source.parse(_document())
    assert release.version == STABLE
    assert release.url == STABLE_URL
    assert release.size == STABLE_SIZE
    # GitHub sends "sha256:<hex>"; the digest Nadare keeps is the hex alone.
    assert release.sha256 == STABLE_SHA


def test_a_newer_prerelease_is_ignored():
    """Tachyon is the unstable stream: newer, but never offered."""
    release = osu_source.parse(_document())
    assert "tachyon" not in release.version
    assert release.sha256 != "1" * 64


def test_a_prerelease_flag_is_not_enough_to_rule_a_build_in():
    """A "-tachyon" tag stays out even when the release says prerelease: false."""
    document = _document()
    document[0]["prerelease"] = False
    assert osu_source.parse(document).version == STABLE


def test_a_lazer_tag_flagged_prerelease_is_skipped():
    """GitHub's own prerelease flag keeps a "-lazer" tag out too, until a later one."""
    document = _document()
    document[1]["prerelease"] = True
    assert osu_source.parse(document).version == "2026.1115.0-lazer"


def test_no_stable_lazer_release_is_a_clear_error():
    document = [item for item in _document() if item["tag_name"].endswith("-tachyon")]
    with pytest.raises(osu_source.DirectError, match="lazer"):
        osu_source.parse(document)


def test_a_missing_digest_is_a_clear_error():
    document = _document()
    for item in document:
        if item["tag_name"] == STABLE:
            for asset in item["assets"]:
                if asset["name"] == "osu.AppImage":
                    del asset["digest"]
    with pytest.raises(osu_source.DirectError, match="checksum"):
        osu_source.parse(document)


def test_a_digest_that_is_not_sha256_is_a_clear_error():
    document = _document()
    for item in document:
        if item["tag_name"] == STABLE:
            for asset in item["assets"]:
                if asset["name"] == "osu.AppImage":
                    asset["digest"] = "sha512:" + "0" * 128
    with pytest.raises(osu_source.DirectError, match="sha256"):
        osu_source.parse(document)


def test_a_release_without_the_appimage_is_a_clear_error():
    document = _document()
    for item in document:
        if item["tag_name"] == STABLE:
            item["assets"] = [a for a in item["assets"] if a["name"] != "osu.AppImage"]
    with pytest.raises(osu_source.DirectError, match="osu.AppImage"):
        osu_source.parse(document)


def test_an_asset_url_off_github_is_refused():
    document = _document()
    for item in document:
        if item["tag_name"] == STABLE:
            for asset in item["assets"]:
                if asset["name"] == "osu.AppImage":
                    asset["browser_download_url"] = "https://elsewhere.example/osu.AppImage"
    with pytest.raises(osu_source.DirectError, match="GitHub"):
        osu_source.parse(document)


def test_resolve_fetches_once_and_then_answers_from_the_cache(monkeypatch):
    calls: list[str] = []

    def fetch(url, headers):
        calls.append(url)
        return json.dumps(_document()).encode()

    first = osu_source.resolve(fetch=fetch, now=1000.0)
    again = osu_source.resolve(fetch=fetch, now=1000.0 + 59 * 60)
    assert first == again
    assert len(calls) == 1
    assert calls[0].startswith("https://api.github.com/")
    assert "ppy/osu" in calls[0]


def test_the_cache_expires_after_an_hour():
    calls: list[str] = []

    def fetch(url, headers):
        calls.append(url)
        return json.dumps(_document()).encode()

    osu_source.resolve(fetch=fetch, now=1000.0)
    osu_source.resolve(fetch=fetch, now=1000.0 + 61 * 60)
    assert len(calls) == 2


def test_a_failed_lookup_falls_back_to_the_last_good_answer():
    good = json.dumps(_document()).encode()

    def fetch(url, headers):
        return good

    first = osu_source.resolve(fetch=fetch, now=1000.0)

    def offline(url, headers):
        raise OSError("no network")

    assert osu_source.resolve(fetch=offline, now=1000.0 + 2 * 3600) == first


def test_a_failed_lookup_with_nothing_cached_says_so():
    def offline(url, headers):
        raise OSError("no network")

    with pytest.raises(OSError):
        osu_source.resolve(fetch=offline, now=1000.0)


# ------------------------------------------------------------------ install / launch
@pytest.fixture
def osu(tmp_path):
    ctx = make_context(tmp_path, "native-osu", {"install_dir": str(tmp_path / "game" / "install")})
    return backends.get("native-osu")(ctx)


def test_status_is_not_installed_until_the_file_is_there(osu):
    assert osu.status().state == "not_installed"
    path = osu.install_dir() / "osu.AppImage"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"#!fake-appimage\n")
    path.chmod(0o755)
    status = osu.status()
    assert status.state == "installed"
    assert status.data["path"] == str(path)


def test_install_writes_the_appimage_checks_it_and_makes_it_executable(osu, monkeypatch):
    body = b"\x7fELF" + bytes(range(256)) * 4
    server = Server({"/osu.AppImage": body})
    try:
        release = _release(
            url=server.url + "/osu.AppImage",
            size=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
        )
        monkeypatch.setattr(osu_source, "resolve", lambda: release)
        osu.install()
    finally:
        server.close()

    path = osu.install_dir() / "osu.AppImage"
    assert path.read_bytes() == body
    assert stat.S_IMODE(path.stat().st_mode) & 0o111 == 0o111
    assert osu.status().state == "installed"


def test_a_wrong_checksum_fails_and_leaves_no_file(osu, monkeypatch):
    body = b"\x7fELF" + b"payload"
    server = Server({"/osu.AppImage": body})
    try:
        release = _release(url=server.url + "/osu.AppImage", size=len(body), sha256="0" * 64)
        monkeypatch.setattr(osu_source, "resolve", lambda: release)
        with pytest.raises(BackendError) as caught:
            osu.install()
    finally:
        server.close()
    assert isinstance(caught.value.__cause__, IntegrityError)

    path = osu.install_dir() / "osu.AppImage"
    assert not path.exists()
    assert not path.with_name(path.name + ".part").exists()
    assert osu.status().state == "not_installed"


def test_a_failed_release_lookup_is_a_backend_error(osu, monkeypatch):
    """Offline or a GitHub error is reported as a clean failure, not a crash (#2322 arch 11)."""

    def offline():
        raise OSError("no network")

    monkeypatch.setattr(osu_source, "resolve", offline)
    with pytest.raises(BackendError, match="no network"):
        osu.install()

    def refused():
        raise osu_source.DirectError("osu!: release 1 lists no files")

    monkeypatch.setattr(osu_source, "resolve", refused)
    with pytest.raises(BackendError, match="lists no files"):
        osu.install()


def test_a_failed_download_is_a_backend_error(osu, monkeypatch):
    release = _release(url="http://127.0.0.1:9/osu.AppImage", size=10, sha256="0" * 64)
    monkeypatch.setattr(osu_source, "resolve", lambda: release)

    def broken(*a, **k):
        raise download.HTTPStatusError("HTTP 403", status=403)

    monkeypatch.setattr(download, "download", broken)
    with pytest.raises(BackendError) as caught:
        osu.install()
    assert isinstance(caught.value.__cause__, download.HTTPStatusError)


def test_cancelling_the_install_stays_a_cancel(osu, monkeypatch):
    release = _release(url="http://127.0.0.1:9/osu.AppImage", size=10, sha256="0" * 64)
    monkeypatch.setattr(osu_source, "resolve", lambda: release)

    def cancelled(*a, **k):
        raise Cancelled()

    monkeypatch.setattr(download, "download", cancelled)
    with pytest.raises(Cancelled):
        osu.install()


def test_launch_runs_the_appimage_itself(osu, monkeypatch):
    path = osu.install_dir() / "osu.AppImage"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"#!fake-appimage\n")
    path.chmod(0o755)
    seen: dict = {}

    def fake_stream(argv, env, **kwargs):
        seen["argv"] = list(argv)
        seen["env"] = dict(env)
        seen.update(kwargs)
        return 0

    monkeypatch.setattr("nadare.backends.native.stream", fake_stream)
    monkeypatch.setattr("nadare.core.sandbox.in_flatpak", lambda: False)
    assert osu.launch() == 0
    assert seen["argv"] == [str(path)]
    flattened = " ".join(seen["argv"]).lower()
    assert "wine" not in flattened and "umu" not in flattened
    assert seen["stop_wine"] is False


def test_launch_refuses_when_nothing_is_installed(osu):
    with pytest.raises(BackendError, match="not installed"):
        osu.launch()


def test_stop_matches_the_appimage_and_the_program_it_starts(osu, monkeypatch):
    path = osu.install_dir() / "osu.AppImage"
    seen: dict = {}

    def fake_scan(query, **kwargs):
        seen["query"] = query
        return [4242]

    monkeypatch.setattr("nadare.backends.native.scan_pids", fake_scan)
    monkeypatch.setattr("nadare.backends.native.stop_pids", lambda pids: seen.update(stopped=pids))
    osu.stop()

    assert seen["stopped"] == [4242]
    assert not seen["query"].args
    assert seen["query"].appimage == str(path)
    assert not seen["query"].names


def _proc_entry(root: Path, pid: int, argv: list[str], env: dict[str, str]) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"\0".join(item.encode() for item in argv) + b"\0")
    (entry / "environ").write_bytes(
        b"".join(f"{key}={value}".encode() + b"\0" for key, value in env.items())
    )


@pytest.fixture
def fake_proc(tmp_path, monkeypatch):
    from nadare.backends import wine

    root = tmp_path / "proc"
    root.mkdir()
    real_scan = wine.scan_pids
    monkeypatch.setattr(wine, "_own_pid", lambda: -1)
    scan = lambda query: real_scan(query, proc_root=root)  # noqa: E731
    monkeypatch.setattr(wine, "scan_pids", scan)
    monkeypatch.setattr("nadare.backends.native.scan_pids", scan)
    return root


def test_only_the_osu_nadare_installed_counts_as_running(osu, fake_proc, tmp_path):
    """The player's own osu! (another AppImage, any name) is not Nadare's game: Stop
    must never close it, and the page must not say it is playing."""
    ours = str(osu.install_dir() / "osu.AppImage")
    theirs = str(tmp_path / "Applications" / "osu.appimage")
    same_name = str(tmp_path / "elsewhere" / "osu.AppImage")
    _proc_entry(fake_proc, 10, [theirs], {})
    _proc_entry(fake_proc, 11, ["/tmp/.mount_osuAAA/usr/bin/osu!"], {"APPIMAGE": theirs})
    _proc_entry(fake_proc, 12, [same_name], {})
    _proc_entry(fake_proc, 13, ["/tmp/.mount_osuBBB/usr/bin/osu!"], {"APPIMAGE": same_name})
    assert osu.game_pids()() == []

    _proc_entry(fake_proc, 20, [ours], {})
    _proc_entry(fake_proc, 21, ["/tmp/.mount_osuCCC/usr/bin/osu!"], {"APPIMAGE": ours})
    assert sorted(osu.game_pids()()) == [20, 21]


def test_status_names_the_version_inside_the_appimage(osu, monkeypatch):
    reads = []
    real = squashfs.read_member
    monkeypatch.setattr(squashfs, "read_member", lambda *a, **k: reads.append(a) or real(*a, **k))
    path = fake_appimage(osu.install_dir() / "osu.AppImage")
    assert osu.status().version == FIRST
    # Read once per file: the page refreshes status often.
    assert osu.status().version == FIRST
    assert len(reads) == 1
    # osu! replaced its own file when it updated: the new version is read again.
    fake_appimage(path, "gzip-next")
    assert osu.status().version == NEXT
    assert len(reads) == 2
    assert sorted(p.name for p in osu.install_dir().iterdir()) == [
        ".osu-version.json",
        "osu.AppImage",
    ]


def test_a_version_that_cannot_be_read_is_left_out(osu):
    path = osu.install_dir() / "osu.AppImage"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"#!fake-appimage\n")
    path.chmod(0o755)
    status = osu.status()
    assert status.state == "installed"
    assert status.version is None


def test_osu_says_it_updates_itself():
    assert backends.self_updates("native-osu")
    assert not backends.self_updates("no-such-kind")


# ------------------------------------------------------------------ uninstall
def test_uninstall_keeps_osus_own_data_folder(tmp_path, monkeypatch):
    install = tmp_path / "library" / "Nadare" / "osu!" / "install"
    install.mkdir(parents=True)
    (install / "osu.AppImage").write_bytes(b"#!fake-appimage\n")

    cfg_path = tmp_path / "config.json"
    from nadare.core.config import Config

    cfg = Config.load(cfg_path)
    cfg.add_profile(
        "osu",
        backend="native-osu",
        title="osu!",
        install_dir=str(install),
        owned_trees=["install_dir"],
    )
    cfg.save()

    data = Path.home() / ".local" / "share" / "osu"
    (data / "beatmaps").mkdir(parents=True)
    (data / "beatmaps" / "map.osu").write_text("mine", encoding="utf-8")

    monkeypatch.setattr(removal, "_running_problem", lambda *a, **k: None)
    removal.remove_game(
        cfg, "osu", delete_trees=["install_dir"], applications_dir=tmp_path / "apps"
    )

    assert not install.exists()
    assert (data / "beatmaps" / "map.osu").read_text(encoding="utf-8") == "mine"
    assert "osu" not in cfg.profiles


def test_the_uninstall_text_names_the_osu_folder_that_stays():
    note = backends.removal_note("native-osu")
    assert note is not None
    assert ".local/share/osu" in note


# ------------------------------------------------------------------ wiring and the hold
def test_the_kind_is_a_native_backend_not_wine():
    from nadare.backends.native import OsuBackend
    from nadare.backends.winegame import WineGameBackend

    cls = backends.get("native-osu")
    assert cls is OsuBackend
    assert not issubclass(cls, WineGameBackend)
    assert cls.kind == "native-osu"
    assert cls.uses_wine_prefix is False
    assert cls.supports_update is False  # the game updates itself, like Steam games
    assert cls.download_size_hint == cls.install_size_hint


def test_the_kind_has_catalog_storage_and_a_wizard_row():
    assert dk.storage_class("native-osu") == "catalog"
    assert backends.one_per_game("native-osu") is True
    rows = {row[0]: row for row in dk.NATIVE_WIZARD}
    assert rows["native-osu"][1] == "osu!"
    assert rows["native-osu"][-1] == "osu.AppImage"


def test_osu_is_offered():
    assert "native-osu" not in dk.HELD_BACK_KINDS
    entry = next(item for item in storecatalog.entries(query="osu") if item.kind == "native-osu")
    assert entry.title == "osu!"
    assert entry.size_bytes == backends.download_size_hint("native-osu")
    assert entry.delivery_label == dk.NATIVE_LABEL


def test_osu_is_labelled_a_direct_download():
    # Nadare downloads osu! itself from the game's own releases, as for the other direct games.
    assert dk.NATIVE_LABEL == dk.DIRECT_LABEL == "Direct download"
    from nadare.gui.library_cards import backend_label

    assert backend_label("native-osu") == "Direct download"
    assert "native-osu" in {game.kind for game in add_game.available_catalog()}
    assert "native-osu" not in {kind for kind, _title in storecatalog.unavailable_games()}


def test_osu_is_not_published_to_the_index():
    spec = importlib.util.spec_from_file_location(
        "publish_index_osu", Path(__file__).resolve().parents[1] / "scripts" / "publish_index.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    assert "osu" not in set(module.default_catalog_games())
