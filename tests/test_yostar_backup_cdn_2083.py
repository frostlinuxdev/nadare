# SPDX-License-Identifier: GPL-3.0-or-later
"""#2083: a Yostar manifest's optional backup CDN base reaches every download.

The CI manifest generator publishes the launcher's backup CDN next to the primary one
as ``backup_base_url``; the client turns each file into the same relative path on that
base and lets ``directdl``'s mirror failover use it (#2118). A manifest without the
field, or with one the host rules do not accept, keeps today's single-URL behaviour.

No test touches the network: the generator's HTTP layer is a fake and the install
fixtures are loopback servers.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import socketserver
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

from nadare.core import directdl, yostar
from nadare.core import download as dl

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "ci" / "yostar-manifests" / "generate.py"

#: The signed launcher call that names the publisher's package CDNs.
_CDN_PATH = "/api/launcher/advanced/game/download/cdn"

FILES = {
    "Game.exe": b"exe-bytes",
    "data/a.bin": b"a" * 100,
    "data/c d#e.bin": b"spaces and hash",
}

BASE = "https://cdn.yo-star.com/game/asset"
BACKUP = "https://cdn-bak.yo-star.com/game/asset"


def _manifest(
    *,
    base_url: str = BASE,
    backup_base_url: str = "",
    source: str = "",
) -> yostar.Manifest:
    return yostar.Manifest(
        game_tag="StellaSora_EN",
        version="7",
        base_url=base_url,
        generated_at="",
        files=tuple(
            yostar.ManifestFile(path, len(data), yostar.crc64(data))
            for path, data in FILES.items()
        ),
        source=source,
        backup_base_url=backup_base_url,
    )


def _quoted(path: str) -> str:
    return urllib.parse.quote(path, safe="/")


# ---------------------------------------------------------------------------
# client: the backup base becomes a mirror on every file
# ---------------------------------------------------------------------------
def test_plan_gives_every_file_the_same_path_on_the_backup_base() -> None:
    plan = yostar.to_plan(_manifest(backup_base_url=BACKUP))
    assert len(plan.files) == len(FILES)
    for entry, name in zip(plan.files, FILES, strict=True):
        assert entry.url == f"{BASE}/{_quoted(name)}"
        assert entry.mirrors == (f"{BACKUP}/{_quoted(name)}",)
        assert entry.size == len(FILES[name])
        assert entry.crc64 == yostar.crc64(FILES[name])


def test_manifest_without_backup_base_keeps_todays_plan() -> None:
    """The nearest neighbour: an index published before #2083 must plan exactly as today."""
    plan = yostar.to_plan(_manifest())
    for entry, name in zip(plan.files, FILES, strict=True):
        assert entry.url == f"{BASE}/{_quoted(name)}"
        assert entry.mirrors == ()


def test_backup_base_equal_to_the_primary_adds_no_mirror() -> None:
    plan = yostar.to_plan(_manifest(backup_base_url=BASE + "/"))
    assert all(entry.mirrors == () for entry in plan.files)


def test_untrusted_backup_base_is_ignored_not_refused() -> None:
    """A backup the host rules reject is dropped; the primary install still works."""
    plan = yostar.to_plan(_manifest(backup_base_url="https://mirror.example.test/game"))
    assert all(entry.mirrors == () for entry in plan.files)
    assert all(entry.url.startswith(BASE) for entry in plan.files)


def test_allowed_hosts_can_vouch_for_the_backup_host() -> None:
    plan = yostar.to_plan(
        _manifest(backup_base_url="https://mirror.example.test/game"),
        allowed_hosts={"mirror.example.test"},
    )
    for entry, name in zip(plan.files, FILES, strict=True):
        assert entry.mirrors == (f"https://mirror.example.test/game/{_quoted(name)}",)


def test_loopback_backup_base_only_from_a_local_manifest() -> None:
    remote = _manifest(
        backup_base_url="http://127.0.0.1:9/game",
        source="https://cdn.yo-star.com/index.json",
    )
    assert all(entry.mirrors == () for entry in yostar.to_plan(remote).files)

    local = _manifest(backup_base_url="http://127.0.0.1:9/game", source="/tmp/manifest.json")
    assert yostar.to_plan(local).files[0].mirrors == ("http://127.0.0.1:9/game/Game.exe",)


# ---------------------------------------------------------------------------
# client: the manifest field is optional and validated when present
# ---------------------------------------------------------------------------
def _payload(**extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "game_tag": "StellaSora_EN",
        "version": "7",
        "base_url": BASE,
        "generated_at": "t",
        "files": [{"path": "Game.exe", "size": 1, "crc64": 1}],
    }
    payload.update(extra)
    return payload


def test_manifest_file_reads_the_optional_backup_base(tmp_path: Path) -> None:
    path = tmp_path / "StellaSora_EN.json"
    path.write_text(json.dumps(_payload(backup_base_url=BACKUP)), encoding="utf-8")
    manifest = yostar.load_manifest(str(path))
    assert manifest.backup_base_url == BACKUP
    assert yostar.to_plan(manifest).files[0].mirrors == (f"{BACKUP}/Game.exe",)

    path.write_text(json.dumps(_payload()), encoding="utf-8")
    assert yostar.load_manifest(str(path)).backup_base_url == ""


@pytest.mark.parametrize(
    "value",
    ["ftp://cdn-bak.yo-star.com/game", "cdn-bak.yo-star.com/game", 7, ["https://x.test/"]],
)
def test_a_malformed_backup_base_is_a_manifest_error(value: object) -> None:
    with pytest.raises(yostar.ManifestError, match="backup_base_url"):
        yostar._parse_manifest(_payload(backup_base_url=value))


# ---------------------------------------------------------------------------
# client: end to end through directdl (loopback CDN, verified install)
# ---------------------------------------------------------------------------
@pytest.fixture
def cdn():
    """A loopback CDN with ``/primary`` and ``/backup`` trees and a hit log.

    ``state["primary_up"]`` decides whether ``/primary`` serves files or answers 503.
    """

    served: dict[str, bytes] = {}
    hits: list[str] = []
    state = {"primary_up": False}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
            hits.append(path)
            primary = path.startswith("/primary/")
            data = None
            if primary and state["primary_up"]:
                data = served.get(path.removeprefix("/primary/"))
            elif not primary:
                data = served.get(path.removeprefix("/backup/"))
            if data is None:
                self.send_response(503 if primary else 404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    served.update(FILES)
    try:
        yield served, hits, state, f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_directdl_sync_fails_over_to_the_backup_base(cdn, tmp_path: Path, monkeypatch) -> None:
    _served, hits, _state, base = cdn
    manifest = _manifest(
        base_url=f"{base}/primary",
        backup_base_url=f"{base}/backup",
        source=str(tmp_path / "manifest.json"),
    )
    monkeypatch.setattr(dl, "_sleep", lambda *a, **k: None)
    dest = tmp_path / "StellaSora_EN"
    directdl.sync(yostar.to_plan(manifest), dest, workers=1)

    assert (dest / "Game.exe").read_bytes() == FILES["Game.exe"]
    assert (dest / "data/c d#e.bin").read_bytes() == FILES["data/c d#e.bin"]
    assert hits.count("/primary/Game.exe") == dl.DEFAULT_RETRIES
    assert hits.count("/backup/Game.exe") == 1


def test_directdl_sync_never_touches_the_backup_when_the_primary_works(
    cdn, tmp_path: Path, monkeypatch
) -> None:
    _served, hits, state, base = cdn
    state["primary_up"] = True
    manifest = _manifest(
        base_url=f"{base}/primary",
        backup_base_url=f"{base}/backup",
        source=str(tmp_path / "manifest.json"),
    )
    monkeypatch.setattr(dl, "_sleep", lambda *a, **k: None)
    directdl.sync(yostar.to_plan(manifest), tmp_path / "game", workers=1)

    assert (tmp_path / "game/Game.exe").read_bytes() == FILES["Game.exe"]
    assert hits and not any(hit.startswith("/backup/") for hit in hits)


# ---------------------------------------------------------------------------
# index side: the generator publishes the launcher's backup CDN
# ---------------------------------------------------------------------------
def _load_generator():
    spec = importlib.util.spec_from_file_location("yostar_generate_2083", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["yostar_generate_2083"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def gen():
    return _load_generator()


class FakeHttp:
    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.requests: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str] | None = None) -> bytes:
        self.requests.append((url, dict(headers or {})))
        if url not in self.routes:
            raise AssertionError(f"unexpected URL: {url}")
        payload = self.routes[url]
        if isinstance(payload, bytes):
            return payload
        if isinstance(payload, BaseException):
            raise payload
        return json.dumps(payload).encode()

    def signed(self) -> list[str]:
        return [url for url, headers in self.requests if "Authorization" in headers]


def _routes(gen, cdn: object) -> dict[str, object]:
    cfg_url = gen.API_BASE + "/api/launcher/game/config"
    info_url = gen.API_BASE + "/api/launcher/game/config/json?version=7&file_path=pc/manifest.json"
    raw_url = "https://cdn.yo-star.com/pc/7/manifest.json"
    return {
        cfg_url: {
            "data": {"game_latest_version": 7, "game_latest_file_path": "pc/manifest.json"}
        },
        info_url: {"data": {"url": raw_url}},
        raw_url: {
            "source": "game/asset",
            "file": [{"path": "Game.exe", "hash": str(yostar.crc64(b"exe")), "size": 3}],
        },
        gen.API_BASE + _CDN_PATH: cdn,
    }


def test_generator_publishes_the_backup_base_next_to_the_primary(gen, monkeypatch) -> None:
    fake = FakeHttp(
        _routes(
            gen,
            {"data": {"primary_cdn": BASE, "back_up_cdn": "https://cdn-bak.yo-star.com/"}},
        )
    )
    monkeypatch.setattr(gen, "_http_get", fake, raising=False)
    manifest = gen.generate_game("StellaSora_EN", "1.2.3", "test-salt")

    assert manifest["base_url"] == BASE
    # The backup carries the same asset source as the primary, so paths line up.
    assert manifest["backup_base_url"] == BACKUP
    # The call is signed like the other launcher calls.
    assert gen.API_BASE + _CDN_PATH in fake.signed()
    # What is published is what the client reads.
    parsed = yostar._parse_manifest(manifest, "")
    assert parsed.backup_base_url == BACKUP
    assert yostar.to_plan(parsed).files[0].mirrors == (f"{BACKUP}/Game.exe",)


def test_generator_publishes_no_backup_base_when_the_cdn_call_fails(gen, monkeypatch) -> None:
    fake = FakeHttp(_routes(gen, {"code": 403, "msg": "signature mismatch"}))
    monkeypatch.setattr(gen, "_http_get", fake, raising=False)
    manifest = gen.generate_game("StellaSora_EN", "1.2.3", "test-salt")

    assert gen.API_BASE + _CDN_PATH in fake.signed()
    assert "backup_base_url" not in manifest
    assert manifest["base_url"] == BASE


@pytest.mark.parametrize(
    "cdn",
    [
        {"data": {}},
        {"data": {"primary_cdn": BASE}},
        {"data": {"back_up_cdn": "ftp://cdn-bak.yo-star.com/game"}},
        {"data": {"back_up_cdn": "https://cdn-bak.yo-star.com/game?token=x"}},
        {"data": {"back_up_cdn": "https://user:pw@cdn-bak.yo-star.com/game"}},
    ],
)
def test_generator_needs_a_plain_http_backup_cdn(gen, monkeypatch, cdn) -> None:
    fake = FakeHttp(_routes(gen, cdn))
    monkeypatch.setattr(gen, "_http_get", fake, raising=False)
    manifest = gen.generate_game("StellaSora_EN", "1.2.3", "test-salt")
    assert gen.API_BASE + _CDN_PATH in fake.signed()
    assert "backup_base_url" not in manifest
    assert yostar._parse_manifest(manifest, "").files


def test_generator_tolerates_a_cdn_call_that_raises(gen, monkeypatch) -> None:
    fake = FakeHttp(_routes(gen, OSError("connection reset")))
    monkeypatch.setattr(gen, "_http_get", fake, raising=False)
    manifest = gen.generate_game("StellaSora_EN", "1.2.3", "test-salt")
    assert gen.API_BASE + _CDN_PATH in fake.signed()
    assert manifest["files"] and "backup_base_url" not in manifest
