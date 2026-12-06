# SPDX-License-Identifier: GPL-3.0-or-later
"""#2082: Aether Gazer's Repair also checks the game's own hot-update bundles.

The publisher's launcher (Repair Game Assets) reads ``get_game_hot_update_version``, which
names an ``assethash_*.bytes`` list on two CDNs; it hashes ``StreamingAssets/Windows/**/*.ys``
and deletes the bundles that do not match, so the game downloads them again at its next
start. The fixtures are the live replies (the asset list trimmed to a few rows). No test
reaches the network: every fetch goes through the fake below.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends import aethergazer_assets, direct
from nadare.backends import winegame as wg
from nadare.core import directdl as dd
from nadare.core.events import Cancel, Cancelled

FIXTURES = Path(__file__).parent / "fixtures" / "aethergazer"
HOT = json.loads((FIXTURES / "hot_update_version.json").read_text(encoding="utf-8"))
RECORDED = json.loads((FIXTURES / "assethash_sample.json").read_text(encoding="utf-8"))
API = aethergazer_assets.API_URL
LIST_NAME = HOT["data"]["assethash"]
CDN_A = "https://skzy-us-download-ali.yongshigame.com/pc/resources/"
CDN_B = "https://skzy-us-download.aethergazer.com/pc/resources/"
LIST_A = CDN_A + LIST_NAME
LIST_B = CDN_B + LIST_NAME
#: Where the game keeps its hot-update bundles, below the install folder.
ASSETS = "AetherGazer_Data/StreamingAssets/Windows"
NAME = "allshaders.ys"
NESTED = "animatorcontroller/commonitem/commonitem.ys"


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _version_body(download: str = CDN_A + ";" + CDN_B, name: str = LIST_NAME) -> bytes:
    """The recorded hot-update reply, with the list hosts/filename a test needs."""
    body = json.loads(json.dumps(HOT))
    body["data"]["downloadUrl"] = download
    body["data"]["assethash"] = name
    return json.dumps(body).encode()


def _list_body(
    hashes: dict[str, str] | None = None, extra_rows: tuple[str, ...] = ()
) -> bytes:
    """The recorded asset list, with some rows' MD5s replaced, then ``extra_rows``."""
    body = json.loads(json.dumps(RECORDED))
    rows = []
    for row in body["assetHashList"]:
        name, digest, size = row.split("|")
        rows.append(f"{name}|{(hashes or {}).get(name, digest)}|{size}")
    body["assetHashList"] = rows + list(extra_rows)
    return json.dumps(body).encode()


class FakeFetch:
    """Serves ``routes`` (URL -> bytes or an exception to raise) and records every call."""

    def __init__(self, routes: dict[str, bytes | Exception]):
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, url: str, headers=None) -> bytes:
        self.calls.append(url)
        value = self.routes[url]
        if isinstance(value, Exception):
            raise value
        return value


def _install(tmp_path: Path, files: dict[str, bytes]) -> Path:
    """An install folder whose hot-update bundles are ``files`` (relative to ``ASSETS``)."""
    root = tmp_path / "game"
    for name, data in files.items():
        path = root / ASSETS / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


# --------------------------------------------------------------- the asset list
def test_a_bundle_that_does_not_match_the_list_is_removed(tmp_path):
    root = _install(tmp_path, {NAME: b"broken-bundle"})
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.checked == 1 and report.removed == 1
    assert not (root / ASSETS / NAME).exists()


def test_a_matching_bundle_is_kept(tmp_path):
    root = _install(tmp_path, {NAME: b"good-bundle"})
    fetch = FakeFetch(
        {API: _version_body(), LIST_A: _list_body({NAME: _md5(b"good-bundle")})}
    )

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.checked == 1 and report.removed == 0
    assert (root / ASSETS / NAME).read_bytes() == b"good-bundle"


def test_a_bundle_the_list_does_not_name_is_kept(tmp_path):
    root = _install(tmp_path, {NAME: b"broken-bundle", "myextra.ys": b"player file"})
    fetch = FakeFetch(
        {API: _version_body(), LIST_A: _list_body({NAME: _md5(b"broken-bundle")})}
    )

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.removed == 0
    assert (root / ASSETS / "myextra.ys").read_bytes() == b"player file"


def test_a_list_row_that_does_not_name_a_ys_file_is_ignored(tmp_path):
    root = _install(tmp_path, {"config.ini": b"keep me"})
    row = "config.ini|" + "0" * 32 + "|7"
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body(extra_rows=(row,))})

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.checked == 0 and report.removed == 0
    assert (root / ASSETS / "config.ini").read_bytes() == b"keep me"


def test_a_nested_bundle_is_checked_by_its_relative_name(tmp_path):
    root = _install(tmp_path, {NESTED: b"broken-nested"})
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.checked == 1 and report.removed == 1
    assert not (root / ASSETS / NESTED).exists()


def test_the_second_cdn_is_used_when_the_first_does_not_answer():
    fetch = FakeFetch(
        {
            API: _version_body(),
            LIST_A: dd.DirectError("HTTP 503"),
            LIST_B: _list_body(),
        }
    )

    hashes = aethergazer_assets.asset_hashes(fetch)

    assert NAME in hashes and hashes[NAME] == RECORDED["assetHashList"][0].split("|")[1]
    assert fetch.calls == [API, LIST_A, LIST_B]


def test_every_cdn_failing_leaves_no_hashes():
    fetch = FakeFetch(
        {
            API: _version_body(),
            LIST_A: dd.DirectError("HTTP 503"),
            LIST_B: dd.DirectError("HTTP 503"),
        }
    )

    with pytest.raises(dd.DirectError):
        aethergazer_assets.asset_hashes(fetch)


def test_a_list_that_does_not_parse_is_an_error():
    fetch = FakeFetch({API: _version_body(), LIST_A: b"not json at all"})

    with pytest.raises(dd.DirectError):
        aethergazer_assets.asset_hashes(fetch)


@pytest.mark.parametrize(
    "row",
    [
        "../../../../escape.ys|" + "0" * 32 + "|5",
        "/etc/escape.ys|" + "0" * 32 + "|5",
        "C:\\escape.ys|" + "0" * 32 + "|5",
        "notahash.ys|zzzz|5",
    ],
)
def test_a_list_row_that_points_outside_is_ignored(row):
    fetch = FakeFetch(
        {API: _version_body(), LIST_A: _list_body(extra_rows=(row,))}
    )

    hashes = aethergazer_assets.asset_hashes(fetch)

    assert not any("escape" in name or "notahash" in name for name in hashes)


# ------------------------------------------------------------------- file safety
def test_a_symlinked_bundle_is_not_followed(tmp_path):
    root = _install(tmp_path, {})
    outside = tmp_path / "outside.ys"
    outside.write_bytes(b"outside")
    link = root / ASSETS / NAME
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, link)
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.checked == 0 and report.removed == 0
    assert outside.read_bytes() == b"outside"
    assert link.is_symlink()


def test_a_symlinked_assets_folder_is_refused(tmp_path):
    root = _install(tmp_path, {})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / NAME).write_bytes(b"outside")
    link = root / ASSETS
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(elsewhere, link)
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.checked == 0 and report.removed == 0
    assert (elsewhere / NAME).read_bytes() == b"outside"


def test_a_list_row_cannot_reach_a_file_outside_the_folder(tmp_path):
    root = _install(tmp_path, {})
    escape = tmp_path / "escape.ys"
    escape.write_bytes(b"outside")
    row = "../" * 4 + "escape.ys|" + "0" * 32 + "|7"
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body(extra_rows=(row,))})

    report = aethergazer_assets.repair_bundles(root, fetch)

    assert report.checked == 0 and report.removed == 0
    assert escape.read_bytes() == b"outside"


class _SwapOnFirstCheck(Cancel):
    """A cancel token that runs ``swap`` the first time the pass checks it, mid-walk."""

    def __init__(self, swap):
        super().__init__()
        self._swap = swap

    def raise_if_cancelled(self) -> None:
        swap, self._swap = self._swap, None
        if swap is not None:
            swap()
        super().raise_if_cancelled()


def test_a_folder_swapped_for_a_link_during_the_walk_is_not_entered(tmp_path):
    # The first bundle is checked before the subfolder is listed; a link put in the
    # subfolder's place then must not lead the pass outside the game (#2082 review).
    root = _install(tmp_path, {NAME: b"broken-bundle", "sub/inner.ys": b"x"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.ys").write_bytes(b"not the game's")
    row = "sub/victim.ys|" + "0" * 32 + "|5"
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body(extra_rows=(row,))})

    def swap() -> None:
        sub = root / ASSETS / "sub"
        (sub / "inner.ys").unlink()
        sub.rmdir()
        os.symlink(outside, sub)

    aethergazer_assets.repair_bundles(root, fetch, cancel=_SwapOnFirstCheck(swap))

    assert (outside / "victim.ys").read_bytes() == b"not the game's"


def test_a_bundle_swapped_for_a_link_before_it_is_read_is_skipped(tmp_path):
    root = _install(tmp_path, {NAME: b"broken-bundle"})
    outside = tmp_path / "outside.ys"
    outside.write_bytes(b"not the game's")
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})
    bundle = root / ASSETS / NAME

    def swap() -> None:
        bundle.unlink()
        os.symlink(outside, bundle)

    report = aethergazer_assets.repair_bundles(root, fetch, cancel=_SwapOnFirstCheck(swap))

    assert report.removed == 0
    assert bundle.is_symlink() and outside.read_bytes() == b"not the game's"


def test_a_bundle_swapped_for_a_fifo_is_skipped_without_waiting(tmp_path):
    root = _install(tmp_path, {NAME: b"broken-bundle"})
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})
    bundle = root / ASSETS / NAME

    def swap() -> None:
        bundle.unlink()
        os.mkfifo(bundle)

    report = aethergazer_assets.repair_bundles(root, fetch, cancel=_SwapOnFirstCheck(swap))

    assert report.removed == 0 and bundle.exists()


def test_a_cancelled_pass_removes_nothing(tmp_path):
    root = _install(tmp_path, {NAME: b"broken-bundle"})
    fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})
    cancel = Cancel()
    cancel.cancel()

    with pytest.raises(Cancelled):
        aethergazer_assets.repair_bundles(root, fetch, cancel=cancel)

    assert (root / ASSETS / NAME).read_bytes() == b"broken-bundle"


@pytest.mark.parametrize("name", ["../../escape.bytes", "/etc/escape.bytes", "a\\b.bytes", ""])
def test_a_reply_naming_an_unsafe_list_is_refused_before_any_list_request(name):
    fetch = FakeFetch({API: _version_body(name=name)})

    with pytest.raises(dd.DirectError):
        aethergazer_assets.asset_hashes(fetch)

    assert fetch.calls == [API]


def test_a_plain_http_list_host_gets_no_request():
    plain = "http://skzy-us-download.aethergazer.com/pc/resources/"
    fetch = FakeFetch({API: _version_body(download=plain + ";" + CDN_B), LIST_B: _list_body()})

    assert NAME in aethergazer_assets.asset_hashes(fetch)
    assert fetch.calls == [API, LIST_B]


def test_the_list_is_read_with_the_patch_list_size_cap(monkeypatch):
    # The live list is about 7.5 MB, over the usual text cap; a list over the patch-list
    # cap fails the read, and the pass then changes nothing.
    seen = []

    def capped(url, headers=None, **kw):
        seen.append(url)
        raise dd.DirectError("response too large")

    monkeypatch.setattr(aethergazer_assets, "patch_list_fetch", capped)

    with pytest.raises(dd.DirectError):
        aethergazer_assets.asset_hashes()

    assert seen == [API]


# ------------------------------------------------------------- the backend itself
@pytest.fixture
def game(tmp_path, monkeypatch):
    """Aether Gazer installed from a local zip, with a fake asset list."""
    content = b"installed-assets"
    archive = _zip({"AetherGazer.exe": b"MZ", f"{ASSETS}/{NAME}": content})
    srv = Server({"/client.zip": archive})

    def plan(fetch=None) -> dd.Plan:
        return dd.Plan(
            "aethergazer",
            "1",
            archives=(
                dd.Archive(
                    "client.zip",
                    dd.RemoteFile("client.zip", srv.url + "/client.zip", md5=_md5(archive)),
                    stream=True,
                ),
            ),
            exe="AetherGazer.exe",
        )

    monkeypatch.setattr(direct.AetherGazerBackend, "plan_factory", staticmethod(plan))
    monkeypatch.setattr(wg.WineGameBackend, "_ensure_default_runner", lambda self, strict: None)
    monkeypatch.setattr(wg.WineGameBackend, "_ensure_direct_prefix", lambda self: None)
    backend = direct.AetherGazerBackend(
        make_context(tmp_path, "direct-aethergazer", {"prefix": str(tmp_path / "pfx")})
    )
    backend.events = []
    backend.ctx.emit = backend.events.append
    backend.asset_fetch = FakeFetch(
        {API: _version_body(), LIST_A: _list_body({NAME: _md5(content)})}
    )
    backend.content = content
    yield backend
    srv.close()


def _log(game) -> str:
    return "\n".join(event.message for event in game.events if event.kind == "log")


def test_repair_removes_a_damaged_bundle_and_says_so(game):
    game.install()
    game.asset_fetch = FakeFetch({API: _version_body(), LIST_A: _list_body()})
    bundle = game.install_dir() / ASSETS / NAME
    assert bundle.is_file()

    game.repair()

    assert not bundle.exists()
    assert "removed 1 damaged game asset" in _log(game)


def test_repair_keeps_a_matching_bundle(game):
    game.install()

    game.repair()

    bundle = game.install_dir() / ASSETS / NAME
    assert bundle.read_bytes() == game.content
    assert "match the publisher's list" in _log(game)


def test_repair_still_restores_the_base_files_when_the_list_fails(game):
    game.install()
    exe = game.install_dir() / "AetherGazer.exe"
    exe.unlink()
    bundle = game.install_dir() / ASSETS / NAME
    bundle.write_bytes(b"tampered")
    game.asset_fetch = FakeFetch({API: dd.DirectError("HTTP 503")})

    game.repair()

    # Today's Repair ran as before: the zip restored both files.
    assert exe.read_bytes() == b"MZ"
    assert bundle.read_bytes() == game.content
    assert "asset check was skipped" in _log(game)


def test_repair_says_skipped_when_the_list_does_not_parse(game):
    game.install()
    game.asset_fetch = FakeFetch({API: _version_body(), LIST_A: b"<html>maintenance"})

    game.repair()

    assert "asset check was skipped" in _log(game)
    assert (game.install_dir() / ASSETS / NAME).read_bytes() == game.content
