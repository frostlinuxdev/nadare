# SPDX-License-Identifier: GPL-3.0-or-later
"""#2381. Read both generations of launcherless manifests."""

import io
import json
from dataclasses import replace

import pytest
import zstandard
from _rail_fixtures import Repo, _message, md5

from nadare.core import railrepo as rail
from nadare.core.sources import nikke

A = 2**63 + 9
B = 17


def group(size, ident, group_id):
    chunk = _message((1, size), (2, size + 1), (3, ident), (4, 3), (5, ident + 1))
    return (14, _message((1, size), (2, size + 1), (3, group_id), (4, chunk)))


def record(size, attr, digest=None, *refs):
    return (
        15,
        _message(
            (1, size),
            (2, digest),
            (3, attr),
            *((5, _message((1, n), (3, ident))) for n, ident in refs),
        ),
    )


def parse(repo):
    return rail.parse_manifest(repo.manifest, rail.repositories(repo.version_info())[0])


def v3(*files, count=None, **kwargs):
    names = {str(i): None for i in range(len(files) if count is None else count)}
    records = [group(2, A, 41), group(3, B, 42), *files]
    return parse(Repo(names, version=3, records=records, **kwargs))


def test_versions_and_shared_chunks(tmp_path):
    entries = v3(
        record(0, 16),
        record(0, 128),
        record(5, 32, md5(b"abcde"), (3, B), (2, A)),
        record(2, 32, md5(b"de"), (2, A)),
    )
    legacy = parse(Repo({"0": None, "1": b"", "2": b"abcde", "3": b"de"}))
    assert [(e.path, e.is_dir, e.size, e.md5) for e in entries] == [
        (e.path, e.is_dir, e.size, e.md5) for e in legacy
    ]
    assert not entries[0].chunks and not entries[1].chunks
    first, second = entries[2].chunks
    assert [
        (c.size, c.compressed_size, c.method, c.chunk_id, c.wire_id, c.group_id)
        for c in (first, second)
    ] == [(3, 4, 3, B, B + 1, 42), (2, 3, 3, A, A + 1, 41)]
    assert entries[3].chunks == (second,)
    assert not first.md5 and not first.compressed_md5
    assert rail.chunk_url("cdn", first) == "cdn/bundles/00/000000000000002a00000004.bundle"
    path = tmp_path / "2"
    path.write_bytes(b"abcde")
    assert rail._keep_existing(path, 5, entries[2].md5)
    path.write_bytes(b"wrong")
    assert not rail._keep_existing(path, 5, entries[2].md5)
    with pytest.raises(rail.RailError, match="^unsupported manifest version$"):
        parse(Repo({"x": b"x"}, version=4))


@pytest.mark.parametrize(
    ("file", "options", "error"),
    [
        (record(3, 32, md5(b"abc"), (2, A)), {}, "do not add up"),
        (record(2, 32, md5(b"de"), (2, 999)), {}, "unknown chunk"),
        (record(3, 32, md5(b"abc"), (3, A)), {}, "unknown chunk"),
        (record(0, 16), {"count": 0}, "path count"),
        (record(0, 64), {}, "unsupported attributes"),
        (record(2, 16, None, (2, A)), {}, "directory"),
        (record(2, 32, None, (2, A)), {}, "no valid MD5"),
        (record(0, 16), {"encryption": 1}, "encrypted chunks"),
    ],
)
def test_invalid_v3(file, options, error):
    with pytest.raises(rail.RailError, match=error):
        v3(file, **options)


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        (group(2, A, 43), "duplicate chunk"),
        ((14, _message((1, 1), (2, 0), (3, 43))), "group size"),
        ((14, _message((1, 0), (2, 1), (3, 43))), "group size"),
    ],
)
def test_invalid_group(extra, error):
    records = [group(2, A, 41), extra, record(2, 32, md5(b"de"), (2, A))]
    with pytest.raises(rail.RailError, match=error):
        parse(Repo({"file": None}, version=3, records=records))


@pytest.mark.parametrize("gid,size", [(-1, 1), (2**64, 1), (1, -1), (1, 0), (1, 32 * 1024**2 + 1)])
def test_bundle_limits(gid, size):
    chunk = v3(record(2, 32, md5(b"de"), (2, A)))[0].chunks[0]
    with pytest.raises(rail.RailError, match="bundle"):
        rail.chunk_url("cdn", replace(chunk, group_id=gid, group_size=size))


def packed_repo(piece=b"abc", fault=""):
    compress = zstandard.ZstdCompressor().compress
    prefix, middle, tail = compress(b"unused"), compress(piece), compress(b"defg")
    if fault == "unknown":
        middle = zstandard.ZstdCompressor(write_content_size=False).compress(piece)
    if fault == "bad":
        middle = bytes(len(middle))

    def bundle(gid, *chunks):
        wire = b"".join(data for _, _, data in chunks)
        descriptors = [
            (4, _message((1, n), (2, len(data)), (3, ident), (4, 3), (5, ident + 1)))
            for n, ident, data in chunks
        ]
        return (
            14,
            _message((1, sum(n for n, _, _ in chunks)), (2, len(wire)), (3, gid), *descriptors),
        )

    records = [
        bundle(A, (6, 1, prefix), (3, 2, middle)),
        bundle(B, (4, 3, tail)),
        record(10, 32, md5(b"abcdefgabc"), (3, 2), (4, 3), (3, 2)),
        record(3, 32, md5(b"abc"), (3, 2)),
    ]
    repo = Repo(
        {"one": None, "two": None},
        version=3,
        records=records,
        cdn_root=f"https://{nikke.CDN_HOST}/test",
    )
    first = f"{repo.cdn_root}/bundles/80/8000000000000009{len(prefix + middle):08x}.bundle"
    second = f"{repo.cdn_root}/bundles/00/0000000000000011{len(tail):08x}.bundle"
    repo.cdn.update({first: prefix + middle, second: tail})
    return repo, first, second


def test_game_install_update(tmp_path, monkeypatch):
    repo, first, second = packed_repo()
    calls, events = [], []

    def open_object(url, **kwargs):
        calls.append(url)
        return io.BytesIO(repo.cdn[url])

    monkeypatch.setattr(nikke.download, "http_open", open_object)

    def run():
        return nikke.install_game(
            tmp_path,
            post=lambda *_: json.dumps(
                {
                    "result": {"error_code": 0},
                    "version_info": repo.version_info(game_id=str(nikke.GAME_ID)),
                }
            ).encode(),
            emit=events.append,
        )

    assert run() == rail.InstallResult(2, 13, 2, 0)
    assert (tmp_path / "one").read_bytes() == b"abcdefgabc"
    assert (tmp_path / "two").read_bytes() == b"abc"
    assert calls == [repo.manifest_url, first, second]
    assert events[-1].data["downloaded_bytes"] == len(repo.cdn[first]) + len(repo.cdn[second])
    calls.clear()
    (tmp_path / "two").write_bytes(b"xyz")
    assert run() == rail.InstallResult(2, 13, 1, 1)
    assert calls == [repo.manifest_url, first]
    assert (tmp_path / "two").read_bytes() == b"abc"
    assert events[-1].data["downloaded_bytes"] == len(repo.cdn[first])


@pytest.mark.parametrize(
    ("piece", "fault", "error"),
    [
        (b"ab", "", "frame size"),
        (b"ab", "unknown", "chunk content"),
        (b"abc", "bad", "invalid zstd"),
        (b"xyz", "", "downloaded file"),
        (b"abc", "short", "bundle size"),
        (b"abc", "long", "bundle size"),
    ],
)
def test_corrupt_bundle(tmp_path, piece, fault, error):
    repo, first, _ = packed_repo(piece, fault)
    if fault == "short":
        repo.cdn[first] = repo.cdn[first][:-1]
    if fault == "long":
        repo.cdn[first] += b"x"
    target = tmp_path / "one"
    target.write_bytes(b"old")
    with pytest.raises(rail.RailError, match=error):
        rail.install(
            rail.repositories(repo.version_info()), tmp_path, fetch=lambda url, *_: repo.cdn[url]
        )
    assert target.read_bytes() == b"old"
    assert not (tmp_path / ".nadare-partial").exists()


def test_mixed_install(tmp_path):
    legacy = Repo({"legacy": b"old format"}, repository_id=51)
    repo, _, _ = packed_repo()
    repos = rail.repositories(repo.version_info()) + rail.repositories(legacy.version_info())

    def fetch(url, size, digest):
        if url in legacy.cdn:
            return legacy.fetch(url, size, digest)
        return repo.cdn[url]

    assert rail.install(repos, tmp_path, fetch=fetch).downloaded == 3
    assert (tmp_path / "legacy").read_bytes() == b"old format"
