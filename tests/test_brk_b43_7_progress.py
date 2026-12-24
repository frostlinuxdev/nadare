# SPDX-License-Identifier: GPL-3.0-or-later
from test_lastdiff_chains_2499 import chain  # noqa: F401

from nadare.core import directdl as dd
from nadare.core import kuropatch, lastdiff
from nadare.core.events import Event

RF = dd.RemoteFile("patch", "https://cdn.example/patch", 10)


def _download(emit):
    for value in (0, 0.5, 0, 1):
        emit(Event("progress", "Downloading", value))


def _check(events):
    values = [e.progress for e in events if e.kind == "progress"]
    assert values and values == sorted(values)
    assert values[0] == 0 and values[-1] == 1
    assert any(0 < p < 1 for p in values)


def test_kuro_retries_and_skips(tmp_path, monkeypatch):
    group = kuropatch.Group(RF, (), ())
    events = []

    def apply(group, root, staging, expected, emit, *args):
        _download(emit)
        return "skipped"

    monkeypatch.setattr(kuropatch, "_apply_group", apply)
    kuropatch.apply(
        kuropatch.PatchPlan((group,) * 45), dd.Plan("pgr", "7"), tmp_path, emit=events.append
    )
    _check(events)
    assert any("23 of 45" in e.message for e in events if e.kind == "progress")


def test_object_download_restarts(tmp_path, monkeypatch):
    files = (RF, dd.RemoteFile("other", RF.url, 10))
    rows = [lastdiff.Row(f.path, "b", 10, "a", 10, RF) for f in files]
    plan = dd.Plan("nte", "2", files=files, extra={lastdiff.EXTRA_KEY: rows})
    events = []

    def apply(*args, **kwargs):
        _download(kwargs["emit"])
        return ""

    monkeypatch.setattr(lastdiff, "_apply_one", apply)
    lastdiff.apply(plan, tmp_path, emit=events.append)
    _check(events)


def test_archive_hops(tmp_path, monkeypatch):
    archive_chain = dd.PatchChain(dd.STATE_DIR + "/old", "A", ("B", "B"))
    archive = dd.Archive("test", RF, chain=archive_chain)
    path = tmp_path / archive_chain.base
    path.parent.mkdir()
    path.write_bytes(b"a")
    monkeypatch.setattr(dd, "_crc32_file", lambda f, *_: "A" if f == path else "B")
    monkeypatch.setattr(dd.xdelta, "find", lambda: "xdelta")
    monkeypatch.setattr(dd.xdelta, "apply", lambda *args, **kw: args[3].write_bytes(b"b"))
    events = []
    dd._apply_xdelta_chain(
        archive, tmp_path, tmp_path, [path, path], emit=events.append, cancel=None
    )
    _check(events)


def test_multiple_hops_in_one_file(chain, tmp_path):  # noqa: F811
    plan, _server = chain
    events = []
    assert lastdiff.apply(plan, tmp_path, emit=events.append).applied == 1
    _check(events)
    assert any("2 of 2" in e.message for e in events if e.kind == "progress")
