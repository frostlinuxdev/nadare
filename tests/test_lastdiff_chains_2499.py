# SPDX-License-Identifier: GPL-3.0-or-later
"""Small multistep updates through the real HDiff reader and the normal sync."""

import dataclasses
import hashlib
import threading

import pytest
from _httpserver import Server

from nadare.core import directdl, hpatch, lastdiff
from nadare.core.events import Cancel, Cancelled
from nadare.core.sources import nte

BASE = b"a" * 100
MIDDLE = BASE + b"b"
END = MIDDLE + b"c"
ROOT = "https://example.invalid"


def _append(data, byte):
    """Uncompressed HDIFF13 with one copy and one literal (sizes below 128)."""
    size = len(data)
    return (
        b"HDIFF13&\0"
        + bytes([size + 1, size, 1, 3, 0, 2, 0, 0, 0, 1, 0])
        + bytes([0, 0, size, 32, size])
        + byte
    )


FIRST = _append(BASE, b"b")
SECOND = _append(MIDDLE, b"c")


def _key(data):
    return f"{hashlib.md5(data).hexdigest()}.{len(data)}"


def _path(data):
    key = _key(data)
    return f"/Res/{key[0]}/{key}"


def _plan(edges, final=END):
    body = "".join(
        f'<Patch oldfile="{_key(a)}" newfile="{_key(b)}" patch="{_key(p)}"/>' for a, b, p in edges
    )
    target = f'filename="game" filesize="{len(final)}" md5="{hashlib.md5(final).hexdigest()}"'
    return nte.plan_from_xml(
        f'<ResList version="1"><Res {target}/></ResList>',
        ROOT,
        "1",
        patches=f"<PatchList>{body}</PatchList>",
    )


@pytest.fixture
def chain(tmp_path):
    server = Server({_path(obj): obj for obj in (FIRST, SECOND, END)})
    (tmp_path / "game").write_bytes(BASE)
    update = _plan(
        [
            (MIDDLE, END, SECOND),
            (BASE, END, b"large" * 16),
            (MIDDLE, BASE, b"cycle"),
            (BASE, MIDDLE, FIRST),
        ]
    )

    def local(remote):
        return dataclasses.replace(remote, url=server.url + remote.url.removeprefix(ROOT))

    rows = tuple(dataclasses.replace(r, patch=local(r.patch)) for r in lastdiff.rows_of(update))
    try:
        yield (
            dataclasses.replace(
                update, files=(local(update.files[0]),), extra={lastdiff.EXTRA_KEY: rows}
            ),
            server,
        )
    finally:
        server.close()


def test_cheaper_chain_wins_even_with_direct_edge_and_cycle(chain, tmp_path, monkeypatch):
    plan, server = chain
    changed = threading.Event()
    original = hpatch.apply
    game = tmp_path / "game"

    def apply(*args, **kwargs):
        assert game.read_bytes() == BASE and not changed.is_set()
        return original(*args, **kwargs)

    monkeypatch.setattr(hpatch, "apply", apply)
    result = lastdiff.apply(plan, tmp_path, changed=changed)
    assert result.applied == 1 and changed.is_set()
    assert result.downloaded_bytes == len(FIRST) + len(SECOND)
    assert result.saved_bytes == len(END) - result.downloaded_bytes
    assert game.read_bytes() == END
    directdl.sync(plan, tmp_path)
    assert server.requests == [_path(FIRST), _path(SECOND)]


@pytest.mark.parametrize("failure", ["hash", "size", "download"])
def test_bad_intermediate_leaves_original_until_whole_sync(chain, tmp_path, failure):
    plan, server = chain
    if failure == "download":
        server.objects[_path(SECOND)] = SECOND[:-1] + b"!"
    else:
        rows = []
        claimed = b"x" * len(MIDDLE) if failure == "hash" else MIDDLE
        digest = hashlib.md5(claimed).hexdigest()
        size = len(MIDDLE) + (failure == "size")
        for row in lastdiff.rows_of(plan):
            if row.new_size == len(MIDDLE):
                row = dataclasses.replace(row, new_md5=digest, new_size=size)
            if row.old_size == len(MIDDLE):
                row = dataclasses.replace(row, old_md5=digest, old_size=size)
            rows.append(row)
        plan.extra[lastdiff.EXTRA_KEY] = rows
    result = lastdiff.apply(plan, tmp_path)
    assert result.skipped == 1 and (tmp_path / "game").read_bytes() == BASE
    assert not (tmp_path / directdl.STATE_DIR / lastdiff.STAGING).exists()
    directdl.sync(plan, tmp_path)
    assert server.requests[0] == _path(FIRST)
    assert (_path(SECOND) in server.requests) == (failure == "download")
    assert server.requests[-1] == _path(END)
    assert (tmp_path / "game").read_bytes() == END


def test_cancel_after_build_then_restart(chain, tmp_path, monkeypatch):
    plan, server = chain
    cancel = Cancel()
    original = hpatch.apply

    def stop(*args, **kwargs):
        built = original(*args, **kwargs)
        if built.read_bytes() == END:
            cancel.cancel()
        return built

    with monkeypatch.context() as patch:
        patch.setattr(hpatch, "apply", stop)
        with pytest.raises(Cancelled):
            lastdiff.apply(plan, tmp_path, cancel=cancel)
    assert (tmp_path / "game").read_bytes() == BASE
    assert not (tmp_path / directdl.STATE_DIR / lastdiff.STAGING).exists()
    assert lastdiff.apply(plan, tmp_path).applied == 1
    assert server.requests == [_path(FIRST), _path(SECOND)] * 2


def test_scratch_includes_previous_output(chain, tmp_path, monkeypatch):
    plan, server = chain
    need = len(MIDDLE) + len(SECOND) + len(END) + lastdiff.SPARE_BYTES
    monkeypatch.setattr(lastdiff.diskspace, "free_bytes", lambda _: need - 1)
    result = lastdiff.apply(plan, tmp_path)
    assert "space" in result.notes[0]
    assert server.requests == []
    assert (tmp_path / "game").read_bytes() == BASE


def test_whole_wins_ties_missing_history_and_overlong_routes():
    def route(edges):
        plan = _plan(edges)
        return lastdiff.route(
            lastdiff.rows_of(plan), hashlib.md5(BASE).hexdigest(), len(BASE), plan.files[0]
        )

    small = (BASE, MIDDLE, FIRST)
    assert route([small, (MIDDLE, END, b"x" * (len(END) - len(FIRST)))]) == ()
    assert route([(MIDDLE, END, SECOND)]) == ()
    versions = [BASE, *(bytes([i]) for i in range(10)), END]
    assert route([(a, b, b"x") for a, b in zip(versions, versions[1:], strict=False)]) == ()


def test_mixed_bases_and_reverted_file(chain, tmp_path):
    plan, server = chain
    files = tuple(dataclasses.replace(plan.files[0], path=p) for p in ("game", "later", "reverted"))
    rows = tuple(
        dataclasses.replace(row, path=f.path) for f in files for row in lastdiff.rows_of(plan)
    )
    plan = dataclasses.replace(plan, files=files, extra={lastdiff.EXTRA_KEY: rows})
    (tmp_path / "later").write_bytes(MIDDLE)
    (tmp_path / "reverted").write_bytes(END)
    result = lastdiff.apply(plan, tmp_path)
    assert result.current == 1 and result.applied == 2
    assert server.requests == [_path(FIRST), _path(SECOND), _path(SECOND)]


def test_linked_staging_is_left_alone_and_sync_fetches_whole(chain, tmp_path):
    plan, server = chain
    staging = tmp_path / directdl.STATE_DIR / lastdiff.STAGING
    staging.parent.mkdir()
    other = tmp_path / "other"
    (other / "1").mkdir(parents=True)
    keep = other / "1" / "keep"
    keep.write_bytes(b"keep")
    staging.symlink_to(other, target_is_directory=True)
    result = lastdiff.apply(plan, tmp_path)
    assert keep.read_bytes() == b"keep"
    assert not result.applied and (tmp_path / "game").read_bytes() == BASE
    directdl.sync(plan, tmp_path)
    assert server.requests == [_path(END)]
    assert (tmp_path / "game").read_bytes() == END


def test_short_second_download_preserves_original_until_sync(chain, tmp_path, monkeypatch):
    plan, server = chain
    download = directdl._download_remote

    def interrupt(rf, path, **kw):
        if rf.md5 == hashlib.md5(SECOND).hexdigest():
            path.with_suffix(".hdiff.part").write_bytes(SECOND[:5])
            raise directdl.DirectError("incomplete download")
        download(rf, path, **kw)

    monkeypatch.setattr(directdl, "_download_remote", interrupt)
    result = lastdiff.apply(plan, tmp_path)
    assert result.skipped == 1 and (tmp_path / "game").read_bytes() == BASE
    assert not (tmp_path / directdl.STATE_DIR / lastdiff.STAGING).exists()
    directdl.sync(plan, tmp_path)
    assert server.requests == [_path(FIRST), _path(END)]
    assert (tmp_path / "game").read_bytes() == END


def test_the_log_does_not_count_files_that_were_already_right(chain, tmp_path):
    plan, _server = chain
    files = tuple(dataclasses.replace(plan.files[0], path=p) for p in ("game", "same", "missing"))
    rows = tuple(
        dataclasses.replace(row, path=f.path) for f in files for row in lastdiff.rows_of(plan)
    )
    plan = dataclasses.replace(plan, files=files, extra={lastdiff.EXTRA_KEY: rows})
    (tmp_path / "same").write_bytes(END)
    said = []
    lastdiff.update(plan, tmp_path, "Game", emit=lambda event: said.append(event.message))
    assert "Game: patched 1 of 2 changed file(s); the rest download in full" in said

    (tmp_path / "missing").write_bytes(END)
    said.clear()
    lastdiff.update(plan, tmp_path, "Game", emit=lambda event: said.append(event.message))
    assert not [line for line in said if "changed file(s)" in line]
