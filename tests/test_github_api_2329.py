# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2329: stop spamming the GitHub API for patcher releases, add fallbacks, persist runner cache.

All network access is faked; no real HTTP request is made.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import subprocess
import sys
import urllib.error
import zipfile
from datetime import datetime
from email.message import Message
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from test_release_signature import sign

from nadare.core import (
    download,
    externalops,
    indexfetch,
    paths,
    releasesig,
    runners,
    updatecheck,
)
from nadare.core import (
    externalpatch as ep,
)
from nadare.core.backends import BackendError
from nadare.core.events import Event

CPDD = ep.CPDD_EN
TORI = ep.TORIKUSHIII_EN
REL = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cpdd_api_release(tag: str) -> dict:
    base = f"https://github.com/{CPDD.repo}/releases/download/{tag}/"
    return {
        "tag_name": tag,
        "prerelease": False,
        "draft": False,
        "assets": [
            {"name": CPDD.exe_asset, "browser_download_url": base + CPDD.exe_asset},
            {"name": CPDD.sums_asset, "browser_download_url": base + CPDD.sums_asset},
        ],
    }


def _tori_api_release(tag: str, sha: str) -> dict:
    name = TORI.zip_asset.format(tag=tag)
    url = f"https://github.com/{TORI.repo}/releases/download/{tag}/{name}"
    return {
        "tag_name": tag,
        "prerelease": False,
        "draft": False,
        "assets": [{"name": name, "browser_download_url": url, "digest": f"sha256:{sha}"}],
    }


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


class FakeCtx:
    cancel = None

    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)


class FakeBackend:
    kind = CPDD.kind

    def __init__(self, root: Path) -> None:
        self.root = root
        self.ctx = FakeCtx()
        self.ran: list[list[str]] = []
        self.said: list[str] = []

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.said.append(text)

    def run_in_prefix(self, args: list[str], cwd: Path, on_start=None) -> int:
        self.ran.append(args)
        if on_start is not None:
            on_start()
        (self.root / REL).write_bytes(b"english patched")
        return 0


@pytest.fixture
def backend(tmp_path: Path) -> FakeBackend:
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2", "game_tag": "AZUPRO_JP"}')
    return FakeBackend(root)


def _seed_cached_exe(tool: ep.ExternalTool, tag: str, content: bytes = b"MZ cached") -> Path:
    exe = paths.cache_dir() / "external" / tool.id / tag / tool.exe_asset
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(content)
    ep._write_checked(exe, _sha(content))
    return exe


def _make_keypair(monkeypatch: pytest.MonkeyPatch):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    fingerprint = hashlib.sha1(public).digest()
    pinned = releasesig.PinnedKey(fingerprint.hex().upper(), public)
    real_verify = releasesig.verify_detached
    monkeypatch.setattr(releasesig, "verify_detached", lambda p, s: real_verify(p, s, key=pinned))
    return key, fingerprint


# ---------------------------------------------------------------- Step 1: cache, ETag, backoff


def test_fresh_cached_release_list_makes_no_api_call(caplog):
    calls: list[str] = []

    def fake_cond(url, *, etag="", **kw):
        calls.append(etag)
        return download.JsonResponse(
            status=200, data=[_cpdd_api_release("patcher-v0.6.30")], etag='"etag-1"'
        )

    now = 1_800_000_000.0
    first = ep.fetch_releases(CPDD, fetch_conditional=fake_cond, now=now)
    assert [r.tag for r in first] == ["patcher-v0.6.30"]
    assert calls == [""]

    cache_file = paths.cache_dir() / "external" / CPDD.id / ep.RELEASES_CACHE_NAME
    assert cache_file.is_file()

    with caplog.at_level(logging.DEBUG, logger="nadare.core.externalpatch"):
        second = ep.fetch_releases(
            CPDD, fetch_conditional=fake_cond, now=now + ep.RELEASES_FRESH_SECONDS - 10
        )
    assert [r.tag for r in second] == ["patcher-v0.6.30"]
    assert calls == [""]  # still only 1 API call
    assert any("cache" in rec.message.lower() for rec in caplog.records)


def test_expired_cache_sends_if_none_match_and_304_reuses_list(caplog):
    seen_etags: list[str] = []

    def fake_cond(url, *, etag="", **kw):
        seen_etags.append(etag)
        if len(seen_etags) == 1:
            return download.JsonResponse(
                status=200,
                data=[_cpdd_api_release("patcher-v0.6.30"), _cpdd_api_release("patcher-v0.6.29")],
                etag='"etag-30"',
            )
        return download.JsonResponse(status=304, data=None, etag='"etag-30"')

    now = 1_800_000_000.0
    first = ep.fetch_releases(CPDD, fetch_conditional=fake_cond, now=now)
    assert [r.tag for r in first] == ["patcher-v0.6.30", "patcher-v0.6.29"]

    later = now + ep.RELEASES_FRESH_SECONDS + 5
    with caplog.at_level(logging.DEBUG, logger="nadare.core.externalpatch"):
        second = ep.fetch_releases(CPDD, fetch_conditional=fake_cond, now=later)
    assert [r.tag for r in second] == ["patcher-v0.6.30", "patcher-v0.6.29"]
    assert seen_etags == ["", '"etag-30"']

    # The 304 refreshed the cache timestamp, so another call right after hits the fresh cache.
    third = ep.fetch_releases(CPDD, fetch_conditional=fake_cond, now=later + 60)
    assert [r.tag for r in third] == ["patcher-v0.6.30", "patcher-v0.6.29"]
    assert len(seen_etags) == 2


def test_after_failure_api_is_not_asked_again_during_backoff():
    calls = 0

    def failing(url, *, etag="", **kw):
        nonlocal calls
        calls += 1
        raise download.HTTPStatusError("HTTP 503 for " + url, status=503, url=url)

    now = 1_800_000_000.0
    with pytest.raises(ep.ReleaseLookupError):
        ep.fetch_releases(
            CPDD,
            fetch_conditional=failing,
            redirect=lambda u: None,
            index_releases=lambda t: None,
            now=now,
        )
    assert calls == 1

    # During backoff, the API is not called again.
    with pytest.raises(ep.ReleaseLookupError):
        ep.fetch_releases(
            CPDD,
            fetch_conditional=failing,
            redirect=lambda u: None,
            index_releases=lambda t: None,
            now=now + 60,
        )
    assert calls == 1

    # After backoff expires, the API is asked again.
    def recovered(url, *, etag="", **kw):
        nonlocal calls
        calls += 1
        return download.JsonResponse(
            status=200, data=[_cpdd_api_release("patcher-v0.6.31")], etag='"etag-31"'
        )

    rels = ep.fetch_releases(
        CPDD,
        fetch_conditional=recovered,
        redirect=lambda u: None,
        index_releases=lambda t: None,
        now=now + ep.RELEASES_BACKOFF_SECONDS + 1,
    )
    assert calls == 2
    assert [r.tag for r in rels] == ["patcher-v0.6.31"]


def test_download_http_open_keeps_ratelimit_headers_and_conditional_handles_304(monkeypatch):
    class FakeResp:
        def __init__(self, body: bytes, hdrs: dict[str, str], status: int = 200) -> None:
            self._buf = io.BytesIO(body)
            self.headers = Message()
            for k, v in hdrs.items():
                self.headers[k] = v
            self.status = status

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def geturl(self) -> str:
            return "https://api.github.com/repos/x/y/releases"

        def close(self) -> None:
            pass

    seen_reqs: list = []
    mode = {"step": "200"}

    class FakeOpener:
        def open(self, req, timeout=None):
            seen_reqs.append(dict(req.header_items()))
            if mode["step"] == "200":
                return FakeResp(b'[{"tag_name": "v1"}]', {"ETag": 'W/"abc"'})
            hdrs = Message()
            if mode["step"] == "304":
                hdrs["ETag"] = 'W/"abc"'
                raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", hdrs, None)
            hdrs["X-RateLimit-Remaining"] = "0"
            hdrs["X-RateLimit-Reset"] = "1800003600"
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", hdrs, None)

    monkeypatch.setattr(download, "_build_opener", lambda redirect_allowed=None: FakeOpener())

    r1 = download.fetch_json_conditional("https://api.github.com/repos/x/y/releases")
    assert r1.status == 200
    assert r1.etag == 'W/"abc"'
    assert r1.data == [{"tag_name": "v1"}]

    mode["step"] = "304"
    r2 = download.fetch_json_conditional(
        "https://api.github.com/repos/x/y/releases", etag='W/"abc"'
    )
    assert r2.status == 304
    assert r2.data is None
    assert seen_reqs[-1].get("If-none-match") == 'W/"abc"'

    mode["step"] = "403"
    with pytest.raises(download.HTTPStatusError) as info:
        download.fetch_json_conditional("https://api.github.com/repos/x/y/releases")
    assert info.value.status == 403
    assert info.value.headers.get("x-ratelimit-remaining") == "0"
    assert info.value.headers.get("x-ratelimit-reset") == "1800003600"


# ---------------------------------------------------------------- Step 2: honest rate-limit message


@pytest.mark.parametrize("status", [403, 429])
def test_ratelimit_remaining_zero_produces_honest_message_with_time(backend, status):
    reset_ts = 1_800_003_600.0
    expected_hhmm = datetime.fromtimestamp(reset_ts).astimezone().strftime("%H:%M")

    def limited(url, *, etag="", **kw):
        raise download.HTTPStatusError(
            f"HTTP {status} for {url}",
            status=status,
            url=url,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(reset_ts)),
            },
        )

    with pytest.raises(ep.RateLimitError) as err:
        ep.fetch_releases(
            CPDD,
            fetch_conditional=limited,
            redirect=lambda u: None,
            index_releases=lambda t: None,
            now=1_800_000_000.0,
        )
    assert expected_hhmm in str(err.value)
    assert "hourly limit" in str(err.value).lower()
    assert "connect and try again" not in str(err.value).lower()

    # Through externalops with no cached exe: still honest, never "connect and try again".
    def raise_limited(tool):
        raise err.value

    with pytest.raises(BackendError) as backend_err:
        externalops.run(backend, CPDD.id, consent=True, fetch_releases=raise_limited)
    msg = str(backend_err.value)
    assert expected_hhmm in msg
    assert "hourly limit" in msg.lower()
    assert "connect and try again" not in msg.lower()


def test_ratelimit_with_cached_copy_runs_it_and_names_version(backend):
    _seed_cached_exe(CPDD, "patcher-v0.6.29")
    reset_ts = 1_800_003_600.0
    expected_hhmm = datetime.fromtimestamp(reset_ts).astimezone().strftime("%H:%M")

    def raise_limited(tool):
        raise ep.RateLimitError(
            f"GitHub's hourly limit for this internet address is used up; "
            f"try again after {expected_hhmm}",
            reset_at=reset_ts,
        )

    record = externalops.run(
        backend,
        CPDD.id,
        consent=True,
        fetch_releases=raise_limited,
        fetch_exe=lambda *a, **k: pytest.fail("should not download when running cached copy"),
    )
    assert record is not None and record.tag == "patcher-v0.6.29"
    assert any("patcher-v0.6.29" in line and expected_hhmm in line for line in backend.said)
    steps = [e.message for e in backend.ctx.events if e.kind == "step"]
    assert any("patcher-v0.6.29" in s and "hourly limit" in s.lower() for s in steps)
    assert not any("github cannot be reached" in s.lower() for s in steps)


def test_403_without_ratelimit_headers_keeps_todays_message(backend):
    def forbidden(url, *, etag="", **kw):
        raise download.HTTPStatusError(f"HTTP 403 for {url}", status=403, url=url)

    with pytest.raises(ep.ReleaseLookupError) as err:
        ep.fetch_releases(
            CPDD,
            fetch_conditional=forbidden,
            redirect=lambda u: None,
            index_releases=lambda t: None,
            now=1_800_000_000.0,
        )
    assert not isinstance(err.value, ep.RateLimitError)
    assert "could not look up the latest CPDD release" in str(err.value)

    def raise_err(tool):
        raise err.value

    with pytest.raises(BackendError) as backend_err:
        externalops.run(backend, CPDD.id, consent=True, fetch_releases=raise_err)
    assert "connect and try again" in str(backend_err.value)


# ---------------------------------------------------------------- Step 3: non-API redirect fallback


def test_api_403_falls_back_to_redirect_and_verifies_sums(tmp_path):
    def limited(url, *, etag="", **kw):
        raise download.HTTPStatusError(
            f"HTTP 403 for {url}",
            status=403,
            url=url,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800003600"},
        )

    def fake_redirect(page: str) -> str | None:
        assert page == f"https://github.com/{CPDD.repo}/releases/latest"
        return f"https://github.com/{CPDD.repo}/releases/tag/patcher-v0.6.30"

    releases = ep.fetch_releases(
        CPDD,
        fetch_conditional=limited,
        redirect=fake_redirect,
        index_releases=lambda t: pytest.fail("should not use index when redirect succeeds"),
        now=1_800_000_000.0,
    )
    assert len(releases) == 1
    rel = releases[0]
    assert rel.tag == "patcher-v0.6.30"
    assert (
        rel.exe_url
        == f"https://github.com/{CPDD.repo}/releases/download/patcher-v0.6.30/{CPDD.exe_asset}"
    )
    assert (
        rel.sums_url
        == f"https://github.com/{CPDD.repo}/releases/download/patcher-v0.6.30/{CPDD.sums_asset}"
    )

    exe_bytes = b"MZ cpdd 0.6.30"
    good_sums = f"{_sha(exe_bytes)}  {CPDD.exe_asset}\n"
    path = ep.fetch_exe(
        CPDD,
        rel,
        tmp_path / "cache",
        get_text=lambda u: good_sums,
        download_file=lambda url, dest, expected_sha256, **k: Path(dest).write_bytes(exe_bytes),
    )
    assert path.read_bytes() == exe_bytes

    # A bad checksum is refused.
    bad_sums = f"{'00' * 32}  {CPDD.exe_asset}\n"
    with pytest.raises(ep.ExternalToolError, match="checksum"):
        ep.fetch_exe(
            CPDD,
            rel,
            tmp_path / "cache-bad",
            get_text=lambda u: bad_sums,
            download_file=lambda url, dest, expected_sha256, **k: Path(dest).write_bytes(exe_bytes),
        )


def test_redirect_without_tool_prefix_is_not_used():
    def api_down(url, *, etag="", **kw):
        raise download.HTTPStatusError(f"HTTP 403 for {url}", status=403, url=url)

    def data_release_redirect(page: str) -> str | None:
        return f"https://github.com/{CPDD.repo}/releases/tag/data-ui-dialogue-20261201"

    with pytest.raises(ep.ReleaseLookupError):
        ep.fetch_releases(
            CPDD,
            fetch_conditional=api_down,
            redirect=data_release_redirect,
            index_releases=lambda t: None,
            now=1_800_000_000.0,
        )


def test_torikushiii_skips_redirect_route():
    def api_down(url, *, etag="", **kw):
        raise download.HTTPStatusError(f"HTTP 403 for {url}", status=403, url=url)

    def must_not_call_redirect(page: str) -> str | None:
        raise AssertionError("redirect route must not be used for torikushiii")

    with pytest.raises(ep.ReleaseLookupError):
        ep.fetch_releases(
            TORI,
            fetch_conditional=api_down,
            redirect=must_not_call_redirect,
            index_releases=lambda t: None,
            now=1_800_000_000.0,
        )


def test_redirect_single_release_skipped_by_crash_history_runs_cached_copy(backend):
    _seed_cached_exe(CPDD, "patcher-v0.6.29")
    cache = paths.cache_dir() / "external" / CPDD.id
    ep.mark_crashed_at_start(CPDD, cache, "patcher-v0.6.30", newest="patcher-v0.6.30")

    def redirect_only(tool):
        return [
            ep.Release(
                tag="patcher-v0.6.30",
                exe_url=f"https://github.com/{CPDD.repo}/releases/download/patcher-v0.6.30/{CPDD.exe_asset}",
                sums_url=f"https://github.com/{CPDD.repo}/releases/download/patcher-v0.6.30/{CPDD.sums_asset}",
            )
        ]

    def no_download(*a, **k):
        pytest.fail("should use cached copy when only release is skipped")

    record = externalops.run(
        backend,
        CPDD.id,
        consent=True,
        fetch_releases=redirect_only,
        fetch_exe=no_download,
    )
    assert record is not None and record.tag == "patcher-v0.6.29"
    assert any("patcher-v0.6.29" in line and "crashed" in line.lower() for line in backend.said)


# ---------------------------------------------------------------- Step 4: signed index backup


def _signed_index_fixture(monkeypatch, tool: ep.ExternalTool, doc: dict, *, bad_sig: bool = False):
    monkeypatch.setenv("NADARE_INDEX_BASE", "https://fixture.invalid/index/")
    key, fp = _make_keypair(monkeypatch)
    body = json.dumps(doc).encode("utf-8")
    sig_bytes = sign(body + (b"!" if bad_sig else b""), key, fp).encode("ascii")
    rel = f"external/{tool.id}.json"
    calls: list[str] = []
    online = {"ok": True}

    def fake_open(url: str, timeout: int = 10, max_bytes: int = 65536) -> bytes:
        calls.append(url)
        if not online["ok"]:
            raise download.DownloadError("offline")
        if url.endswith(rel):
            return body
        if url.endswith(rel + ".asc"):
            return sig_bytes
        raise download.DownloadError(f"HTTP 404 for {url}")

    monkeypatch.setattr(indexfetch, "open_bytes", fake_open)
    return calls, online


def test_api_and_redirect_fail_uses_signed_index_and_caches_last_good(monkeypatch, tmp_path):
    exe_bytes = b"MZ signed index cpdd"
    digest = _sha(exe_bytes)
    doc = {
        "format": 1,
        "tool": CPDD.id,
        "repo": CPDD.repo,
        "generated_at": "2026-12-07T00:00:00Z",
        "releases": [
            {
                "tag": "patcher-v0.6.30",
                "file": CPDD.exe_asset,
                "url": f"https://github.com/{CPDD.repo}/releases/download/patcher-v0.6.30/{CPDD.exe_asset}",
                "sha256": digest,
            },
            {
                "tag": "patcher-v0.6.29",
                "file": CPDD.exe_asset,
                "url": f"https://github.com/{CPDD.repo}/releases/download/patcher-v0.6.29/{CPDD.exe_asset}",
                "sha256": "11" * 32,
            },
        ],
    }
    calls, online = _signed_index_fixture(monkeypatch, CPDD, doc)

    def api_down(url, *, etag="", **kw):
        raise download.HTTPStatusError(f"HTTP 403 for {url}", status=403, url=url)

    rels = ep.fetch_releases(
        CPDD,
        fetch_conditional=api_down,
        redirect=lambda u: None,
        now=1_800_000_000.0,
    )
    assert [r.tag for r in rels] == ["patcher-v0.6.30", "patcher-v0.6.29"]
    assert rels[0].sha256 == digest
    assert any(u.endswith("external/cpdd-en.json") for u in calls)

    # fetch_exe verifies against the signed sha256 without needing SHA256SUMS.txt.
    exe = ep.fetch_exe(
        CPDD,
        rels[0],
        tmp_path / "cache",
        get_text=lambda u: pytest.fail("should not fetch sums when signed sha256 is present"),
        download_file=lambda url, dest, expected_sha256, **k: Path(dest).write_bytes(exe_bytes),
    )
    assert exe.read_bytes() == exe_bytes

    # When mirrors go down later, the last good signed copy on disk is reused.
    online["ok"] = False
    rels_cached = ep.fetch_releases(
        CPDD,
        fetch_conditional=api_down,
        redirect=lambda u: None,
        now=1_800_000_010.0,
    )
    assert [r.tag for r in rels_cached] == ["patcher-v0.6.30", "patcher-v0.6.29"]


def test_index_refuses_bad_signature(monkeypatch):
    doc = {
        "format": 1,
        "tool": CPDD.id,
        "repo": CPDD.repo,
        "generated_at": "2026-12-07T00:00:00Z",
        "releases": [
            {
                "tag": "patcher-v0.6.30",
                "file": CPDD.exe_asset,
                "url": f"https://github.com/{CPDD.repo}/releases/download/patcher-v0.6.30/{CPDD.exe_asset}",
                "sha256": "aa" * 32,
            }
        ],
    }
    _signed_index_fixture(monkeypatch, CPDD, doc, bad_sig=True)

    def api_down(url, *, etag="", **kw):
        raise download.HTTPStatusError(f"HTTP 403 for {url}", status=403, url=url)

    with pytest.raises(ep.ReleaseLookupError):
        ep.fetch_releases(
            CPDD, fetch_conditional=api_down, redirect=lambda u: None, now=1_800_000_000.0
        )


def test_index_refuses_non_github_url(monkeypatch):
    doc = {
        "format": 1,
        "tool": CPDD.id,
        "repo": CPDD.repo,
        "generated_at": "2026-12-07T00:00:00Z",
        "releases": [
            {
                "tag": "patcher-v0.6.30",
                "file": CPDD.exe_asset,
                "url": "https://evil.example/AzurPromiliaEnglish.exe",
                "sha256": "aa" * 32,
            }
        ],
    }
    _signed_index_fixture(monkeypatch, CPDD, doc, bad_sig=False)

    def api_down(url, *, etag="", **kw):
        raise download.HTTPStatusError(f"HTTP 403 for {url}", status=403, url=url)

    with pytest.raises(ep.ReleaseLookupError):
        ep.fetch_releases(
            CPDD, fetch_conditional=api_down, redirect=lambda u: None, now=1_800_000_000.0
        )


def test_torikushiii_with_api_down_uses_signed_index(monkeypatch, tmp_path):
    zip_data = _zip_bytes({TORI.exe_asset: b"MZ tori from index"})
    digest = _sha(zip_data)
    name = TORI.zip_asset.format(tag="v1.8.0")
    doc = {
        "format": 1,
        "tool": TORI.id,
        "repo": TORI.repo,
        "generated_at": "2026-12-07T00:00:00Z",
        "releases": [
            {
                "tag": "v1.8.0",
                "file": name,
                "url": f"https://github.com/{TORI.repo}/releases/download/v1.8.0/{name}",
                "sha256": digest,
            }
        ],
    }
    _signed_index_fixture(monkeypatch, TORI, doc)

    def api_down(url, *, etag="", **kw):
        raise download.HTTPStatusError(
            f"HTTP 403 for {url}",
            status=403,
            url=url,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800003600"},
        )

    rels = ep.fetch_releases(
        TORI,
        fetch_conditional=api_down,
        redirect=lambda u: pytest.fail("torikushiii must skip redirect"),
        now=1_800_000_000.0,
    )
    assert [r.tag for r in rels] == ["v1.8.0"]
    exe = ep.fetch_exe(
        TORI,
        rels[0],
        tmp_path / "cache",
        download_file=lambda url, dest, expected_sha256, **k: Path(dest).write_bytes(zip_data),
    )
    assert exe.read_bytes() == b"MZ tori from index"


def test_every_route_fails_uses_cached_exe_with_crash_history(backend, monkeypatch):
    _seed_cached_exe(CPDD, "patcher-v0.6.28")
    _seed_cached_exe(CPDD, "patcher-v0.6.29")
    _seed_cached_exe(CPDD, "patcher-v0.6.30")
    cache = paths.cache_dir() / "external" / CPDD.id
    ep.save_history(
        CPDD,
        cache,
        ep.ToolHistory(last_good="patcher-v0.6.28", bad={"patcher-v0.6.30": "patcher-v0.6.30"}),
    )

    def api_down(url, *, etag="", **kw):
        raise download.HTTPStatusError(f"HTTP 403 for {url}", status=403, url=url)

    monkeypatch.setattr(download, "fetch_json_conditional", api_down)
    monkeypatch.setattr(updatecheck, "_github_latest_redirect", lambda page, timeout=10: None)

    record = externalops.run(
        backend,
        CPDD.id,
        consent=True,
        fetch_exe=lambda *a, **k: pytest.fail("must not download when every route failed"),
    )
    assert record is not None and record.tag == "patcher-v0.6.28"


def test_make_external_index_script_generates_valid_docs(tmp_path):
    from nadare.core import externalindex

    script = REPO_ROOT / "scripts" / "make_external_index.py"
    assert script.is_file()

    # CPDD input + sums
    cpdd_in = tmp_path / "cpdd_releases.json"
    cpdd_in.write_text(
        json.dumps([_cpdd_api_release("patcher-v0.6.29"), _cpdd_api_release("patcher-v0.6.30")]),
        encoding="utf-8",
    )
    sums_dir = tmp_path / "sums"
    sums_dir.mkdir()
    (sums_dir / "patcher-v0.6.30.txt").write_text(
        f"{'aa' * 32}  {CPDD.exe_asset}\n", encoding="utf-8"
    )
    (sums_dir / "patcher-v0.6.29.txt").write_text(
        f"{'bb' * 32}  {CPDD.exe_asset}\n", encoding="utf-8"
    )
    cpdd_out = tmp_path / "cpdd-en.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--tool",
            CPDD.id,
            "--input",
            str(cpdd_in),
            "--sums-dir",
            str(sums_dir),
            "-o",
            str(cpdd_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "gpg --armor --detach-sign" in proc.stdout
    doc = json.loads(cpdd_out.read_text(encoding="utf-8"))
    rels = externalindex.validate_document(doc, CPDD)
    assert [r.tag for r in rels] == ["patcher-v0.6.30", "patcher-v0.6.29"]
    assert rels[0].sha256 == "aa" * 32

    # torikushiii input (digest comes straight from release JSON)
    tori_in = tmp_path / "tori_releases.json"
    tori_in.write_text(
        json.dumps([_tori_api_release("v1.8.0", "cc" * 32)]),
        encoding="utf-8",
    )
    tori_out = tmp_path / "torikushiii-en.json"
    subprocess.run(
        [
            sys.executable,
            str(script),
            "--tool",
            TORI.id,
            "--input",
            str(tori_in),
            "-o",
            str(tori_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    tori_doc = json.loads(tori_out.read_text(encoding="utf-8"))
    tori_rels = externalindex.validate_document(tori_doc, TORI)
    assert [r.tag for r in tori_rels] == ["v1.8.0"]
    assert tori_rels[0].sha256 == "cc" * 32


# ---------------------------------------------------------------- Step 5: runner disk cache


def test_runner_latest_release_cache_survives_clearing_in_memory_cache(monkeypatch):
    runners.clear_release_cache()
    calls = 0

    def fake_release(spec, tag, **kwargs):
        nonlocal calls
        calls += 1
        return {"tag": "GE-Proton11-20", "published_at": "2026-12-01T00:00:00Z"}

    monkeypatch.setattr(runners, "_release", fake_release)
    spec = runners._spec("ge")
    now = 1_800_000_000.0

    first = runners._latest_release(spec, now=now)
    assert first == {"tag": "GE-Proton11-20", "published_at": "2026-12-01T00:00:00Z"}
    assert calls == 1

    # Simulate a restart: drop only the in-memory cache.
    runners._LATEST_CACHE.clear()
    second = runners._latest_release(spec, now=now + 60)
    assert second == first
    assert calls == 1  # served from disk, no API call

    # After 6 h TTL, the disk cache expires and the API is queried again.
    runners._LATEST_CACHE.clear()
    third = runners._latest_release(spec, now=now + runners.RELEASE_CACHE_SECONDS + 1)
    assert third == first
    assert calls == 2


def test_runner_latest_release_caches_failure_on_disk(monkeypatch):
    runners.clear_release_cache()
    calls = 0

    def failing_release(spec, tag, **kwargs):
        nonlocal calls
        calls += 1
        raise runners.RunnerError("offline")

    monkeypatch.setattr(runners, "_release", failing_release)
    spec = runners._spec("dwproton")
    now = 1_800_000_000.0

    assert runners._latest_release(spec, now=now) is None
    assert calls == 1

    runners._LATEST_CACHE.clear()
    assert runners._latest_release(spec, now=now + 60) is None
    assert calls == 1  # cached failure survived restart
