# SPDX-License-Identifier: GPL-3.0-or-later
"""Stop reaches the runner release lookups (#2322 architecture 10).

``runners.install`` used to ask GitHub for the release and its ``.sha512sum`` without the
caller's Cancel, so Stop waited out a slow GitHub (up to 30 s per request), and a Cancelled
raised inside was reported as a runner error.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest

from nadare.core import download, runners
from nadare.core.events import Cancel, Cancelled

SUM_URL = "https://github.com/o/r/releases/download/v1/x.sha512sum"


def _release_json(tag: str) -> dict:
    stem = f"{tag}-x86_64"
    base = f"https://github.com/o/r/releases/download/{tag}/"
    return {
        "tag_name": tag,
        "published_at": "2026-01-01T00:00:00Z",
        "assets": [
            {
                "name": stem + ".tar.gz",
                "size": 1024,
                "browser_download_url": base + stem + ".tar.gz",
            },
            {
                "name": stem + ".sha512sum",
                "size": 10,
                "browser_download_url": base + stem + ".sha512sum",
            },
        ],
    }


@pytest.fixture(autouse=True)
def _clear_release_cache() -> None:
    runners.clear_release_cache()


def test_install_passes_cancel_to_the_release_lookup_and_the_sum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancel = Cancel()
    seen: dict[str, object] = {}

    def fetch_json(url, **kw):
        seen["fetch_json"] = kw.get("cancel")
        return _release_json("GE-Proton99-1")

    def http_get(url, **kw):
        seen["http_get"] = kw.get("cancel")
        raise Cancelled()

    monkeypatch.setattr(runners.download, "fetch_json", fetch_json)
    monkeypatch.setattr(runners.download, "http_get", http_get)
    with pytest.raises(Cancelled):
        runners.install("ge", latest=True, cancel=cancel)
    assert seen == {"fetch_json": cancel, "http_get": cancel}


def test_a_cancel_inside_the_release_lookup_is_not_a_runner_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def stopped(url, **kw):
        raise Cancelled()

    monkeypatch.setattr(runners.download, "fetch_json", stopped)
    spec = runners._spec("ge")
    with pytest.raises(Cancelled):
        runners._release(spec, None, cancel=Cancel())


def test_a_cancel_inside_the_sum_fetch_is_not_a_runner_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def stopped(url, **kw):
        raise Cancelled()

    monkeypatch.setattr(runners.download, "http_get", stopped)
    with pytest.raises(Cancelled):
        runners._published_sha512({"browser_download_url": SUM_URL}, cancel=Cancel())


def test_fetch_json_stops_a_slow_answer() -> None:
    """A server that trickles its answer is left as soon as Stop is pressed."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    done = threading.Event()

    def trickle() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(4096)
            body = json.dumps({"a": "x" * 4096}).encode()
            conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body))
            for byte in body:
                if done.is_set():
                    return
                try:
                    conn.sendall(bytes([byte]))
                except OSError:
                    return
                time.sleep(0.01)

    server = threading.Thread(target=trickle, daemon=True)
    server.start()
    cancel = Cancel()
    threading.Timer(0.3, cancel.cancel).start()
    started = time.monotonic()
    try:
        with pytest.raises(Cancelled):
            download.fetch_json(f"http://127.0.0.1:{port}/r", timeout=30, cancel=cancel)
    finally:
        done.set()
        listener.close()
        server.join(5)
    assert time.monotonic() - started < 5
