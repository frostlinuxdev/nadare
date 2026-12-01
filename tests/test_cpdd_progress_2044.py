# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2044: the first CPDD press downloads ~26 MB with no feedback; the page must say so.

While the exe downloads, the page reads "Downloading CPDD… x / y" through the usual progress path;
then "Starting CPDD…". A cached exe goes straight to "Starting CPDD…". A failed download is an
error, and the worker ends (the row is usable again).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from nadare.core import download, externalops, externalpatch
from nadare.core.backends import BackendError
from nadare.core.events import Event

TOOL = externalpatch.CPDD_EN
RUNTIME_STEP = "Copying the shared Steam Runtime for Nadare (one time)…"
OPEN_STEP = (
    "CPDD is open in its own window. Choose your language and apply it, then close CPDD "
    "to come back to Nadare."
)
EXE = b"MZ fake exe" * 100
REL = externalpatch.Release(
    tag="patcher-v0.6.20",
    exe_url="https://github.com/x/exe",
    sums_url="https://github.com/x/sums",
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sums(url: str) -> str:
    return f"{_sha(EXE)}  {TOOL.exe_asset}\n"


def _progress_download(url, dest, *, expected_sha256, emit=None, cancel=None):
    """Like download.download: progress events in 3 steps, then the file."""
    total = len(EXE)
    for done in (0, total // 2, total):
        if emit is not None:
            download._emit_progress(emit, "download", done, total)
    Path(dest).write_bytes(EXE)


# --------------------------------------------------------------------------- fetch_exe


def test_fetch_exe_reports_download_progress_with_the_tools_name(tmp_path):
    events: list[Event] = []
    externalpatch.fetch_exe(
        TOOL,
        REL,
        tmp_path,
        get_text=_sums,
        download_file=_progress_download,
        emit=events.append,
    )
    steps = [e.message for e in events if e.kind == "step"]
    assert steps == [f"Downloading {TOOL.short}…"]
    progress = [e for e in events if e.kind == "progress"]
    assert len(progress) == 3
    assert all(e.message.startswith(f"Downloading {TOOL.short}… ") for e in progress)
    assert " / " in progress[-1].message
    assert progress[-1].progress == 1.0
    # The page's speed readout keys on these.
    assert progress[-1].data["stage"] == "download"
    assert progress[-1].data["done"] == len(EXE)


def test_fetch_exe_passes_cancel_to_the_download(tmp_path):
    seen = {}

    def fake(url, dest, *, expected_sha256, emit=None, cancel=None):
        seen["cancel"] = cancel
        Path(dest).write_bytes(EXE)

    token = object()
    externalpatch.fetch_exe(TOOL, REL, tmp_path, get_text=_sums, download_file=fake, cancel=token)
    assert seen["cancel"] is token


def test_a_cached_exe_reports_no_download(tmp_path):
    externalpatch.fetch_exe(TOOL, REL, tmp_path, get_text=_sums, download_file=_progress_download)
    events: list[Event] = []
    externalpatch.fetch_exe(
        TOOL,
        REL,
        tmp_path,
        get_text=_sums,
        download_file=lambda *a, **k: pytest.fail("cached: no download"),
        emit=events.append,
    )
    assert events == []


def test_the_default_download_forwards_progress(tmp_path, monkeypatch):
    seen = {}

    def fake_download(url, dest, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(download, "download", fake_download)
    sink = object()
    externalpatch._default_download(
        "https://github.com/x", tmp_path / "e", "ab" * 32, emit=sink, cancel=None
    )
    assert seen["emit"] is sink


# --------------------------------------------------------------------------- externalops.run


class _Ctx:
    def __init__(self) -> None:
        self.events: list[Event] = []
        self.cancel = None

    def emit(self, event: Event) -> None:
        self.events.append(event)


class _Backend:
    kind = TOOL.kind

    def __init__(self, root: Path) -> None:
        self.root = root
        self.ctx = _Ctx()

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.ctx.emit(Event("log", text))

    def run_in_prefix(self, args, cwd, on_start=None) -> int:
        # The real prefix command can copy the Steam Runtime first, with its own step.
        self.ctx.emit(Event("step", RUNTIME_STEP))
        if on_start is not None:
            on_start()
        self.ctx.emit(Event("log", "TOOL RAN"))
        (self.root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r").write_bytes(b"english")
        return 0


@pytest.fixture
def backend(tmp_path):
    root = tmp_path / "game"
    d = root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles"
    d.mkdir(parents=True)
    (d / "a.r").write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2", "game_tag": "AZUPRO_JP"}')
    return _Backend(root)


def _exe_with_progress(tmp_path):
    def fetch(tool, release, cache_dir, *, emit=None, cancel=None):
        return externalpatch.fetch_exe(
            tool,
            release,
            tmp_path / "cache",
            get_text=_sums,
            download_file=_progress_download,
            emit=emit,
            cancel=cancel,
        )

    return fetch


def test_run_shows_download_then_starting(backend, tmp_path):
    externalops.run(
        backend,
        TOOL.id,
        consent=True,
        fetch_release=lambda t: REL,
        fetch_exe=_exe_with_progress(tmp_path),
    )
    events = backend.ctx.events
    steps = [e.message for e in events if e.kind == "step"]
    assert steps == [
        f"Downloading {TOOL.short}…",
        f"Starting {TOOL.short}…",
        RUNTIME_STEP,
        OPEN_STEP,
    ]
    kinds = [e.kind if e.message != "TOOL RAN" else "RAN" for e in events]
    # Progress comes before "Starting", and "Starting" before the tool runs.
    assert kinds.index("progress") < kinds.index("RAN")
    start = next(i for i, e in enumerate(events) if e.message == f"Starting {TOOL.short}…")
    assert start < kinds.index("RAN")
    assert max(i for i, k in enumerate(kinds) if k == "progress") < start


def test_a_second_run_goes_straight_to_starting(backend, tmp_path):
    fetch = _exe_with_progress(tmp_path)
    externalops.run(backend, TOOL.id, consent=True, fetch_release=lambda t: REL, fetch_exe=fetch)
    backend.ctx.events.clear()
    (backend.root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r").write_bytes(b"japanese")
    externalops.run(backend, TOOL.id, consent=True, fetch_release=lambda t: REL, fetch_exe=fetch)
    steps = [e.message for e in backend.ctx.events if e.kind == "step"]
    assert steps == [f"Starting {TOOL.short}…", RUNTIME_STEP, OPEN_STEP]
    assert not any(e.kind == "progress" for e in backend.ctx.events)


def test_a_failed_download_is_an_error_and_runs_nothing(backend, tmp_path):
    def broken(url, dest, *, expected_sha256, emit=None, cancel=None):
        raise download.DownloadError("connection reset")

    def fetch(tool, release, cache_dir, *, emit=None, cancel=None):
        return externalpatch.fetch_exe(
            tool,
            release,
            tmp_path / "cache",
            get_text=_sums,
            download_file=broken,
            emit=emit,
            cancel=cancel,
        )

    with pytest.raises(BackendError, match="could not download CPDD"):
        externalops.run(
            backend, TOOL.id, consent=True, fetch_release=lambda t: REL, fetch_exe=fetch
        )
    assert not any(e.message == "TOOL RAN" for e in backend.ctx.events)
    assert not any(
        e.kind == "step" and e.message.startswith("Starting") for e in backend.ctx.events
    )


def test_the_open_step_is_the_last_line_while_cpdd_runs(backend, tmp_path):
    """rc3: the runtime copy's line stayed up the whole time CPDD's window was open."""
    externalops.run(
        backend, TOOL.id, consent=True, fetch_release=lambda t: REL,
        fetch_exe=_exe_with_progress(tmp_path),
    )
    events = backend.ctx.events
    ran = next(i for i, e in enumerate(events) if e.message == "TOOL RAN")
    last_step = [e.message for e in events[:ran] if e.kind == "step"][-1]
    assert last_step == OPEN_STEP
    assert [e.message for e in events].count(OPEN_STEP) == 1


def test_a_backend_without_on_start_still_gets_the_open_step(backend, tmp_path):
    def plain(args, cwd):
        backend.ctx.emit(Event("log", "TOOL RAN"))
        (backend.root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r").write_bytes(b"english")
        return 0

    backend.run_in_prefix = plain
    externalops.run(
        backend, TOOL.id, consent=True, fetch_release=lambda t: REL,
        fetch_exe=_exe_with_progress(tmp_path),
    )
    messages = [e.message for e in backend.ctx.events]
    assert messages.count(OPEN_STEP) == 1
    assert messages.index(OPEN_STEP) < messages.index("TOOL RAN")


def test_success_says_to_play_from_nadare(backend, tmp_path):
    externalops.run(
        backend, TOOL.id, consent=True, fetch_release=lambda t: REL,
        fetch_exe=_exe_with_progress(tmp_path),
    )
    done = [e.message for e in backend.ctx.events if e.kind == "done"]
    assert done == [
        "Translated with CPDD. Press Launch in Nadare to start the game; "
        "CPDD does not need to be open."
    ]


# --------------------------------------------------------------------------- the worker


def test_the_worker_passes_the_events_to_the_page(tmp_path, monkeypatch):
    """The page's busy view gets the download step and progress through backend_event."""
    pytest.importorskip("PyQt6")
    from nadare.gui import workers

    def fake_run(backend, tool_id, *, consent):
        backend.ctx.emit(Event("step", f"Downloading {TOOL.short}…"))
        download._emit_progress(backend.ctx.emit, "download", 5, 10)
        return None

    monkeypatch.setattr(workers.externalops, "run", fake_run)
    worker = workers.BackendWorker.__new__(workers.BackendWorker)
    workers.BackendWorker.__init__(
        worker, _ConfigStub(), "azur", "run_external_tool", payload=TOOL.id
    )
    got: list[Event] = []
    worker.backend_event.connect(got.append)
    backend = _Backend(tmp_path / "g")
    backend.ctx.emit = worker._on_event
    worker._dispatch(backend)
    assert [e.kind for e in got] == ["step", "progress"]
    assert got[1].progress == 0.5


class _ConfigStub:
    data: dict = {}
    profiles: dict = {}
