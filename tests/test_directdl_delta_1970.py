# SPDX-License-Identifier: GPL-3.0-or-later
"""A delta plan removes the paths it lists, and falls back to its full plan (#1970).

Mongil's per-build delta is a changed-files zip plus the paths that build dropped. The
delete list goes through the install's path guard, and any delta failure (download, unpack,
delete) downloads the publisher's full zip instead.
"""

from __future__ import annotations

import pytest
from test_directdl_prune import make_zip, md5, server  # noqa: F401 - fixture reuse

from nadare.core import directdl as dd
from nadare.core.events import Cancel, Cancelled


def _archive(srv, name, blob, path, *, slot="client", additive=False, stream=True):
    return dd.Archive(
        name,
        dd.RemoteFile(f"{name}.zip", srv.url + path, len(blob), md5=md5(blob)),
        slot=slot,
        additive=additive,
        stream=stream,
    )


def _installed_v1(server, tmp_path, files):  # noqa: F811
    z1 = make_zip(files)
    srv = server({"/v1.zip": z1})
    dd.sync(dd.Plan("T", "1", archives=(_archive(srv, "g-1", z1, "/v1.zip"),)), tmp_path)
    return srv


def test_a_delta_plan_removes_the_paths_it_lists(server, tmp_path):  # noqa: F811
    srv = _installed_v1(
        server,
        tmp_path,
        {"game.exe": b"v1", "Old/obsolete.pak": b"old", "keep.pak": b"keep"},
    )
    z2 = make_zip({"game.exe": b"v2"})
    srv.objects["/d2.zip"] = z2
    delta = _archive(srv, "d-2", z2, "/d2.zip", additive=True)
    dd.sync(
        dd.Plan("T", "2", archives=(delta,), remove_paths=("Old/obsolete.pak",)),
        tmp_path,
    )

    assert (tmp_path / "game.exe").read_bytes() == b"v2"
    assert not (tmp_path / "Old" / "obsolete.pak").exists()
    assert (tmp_path / "Old").is_dir()  # the file goes; the folder and its other files stay
    assert (tmp_path / "keep.pak").read_bytes() == b"keep"
    assert (tmp_path / dd.STATE_DIR / "g-1.done").is_file()  # the delta did not supersede it
    assert (tmp_path / dd.STATE_DIR / "d-2.done").is_file()


def test_a_listed_path_that_is_already_gone_is_ignored(server, tmp_path):  # noqa: F811
    _installed_v1(server, tmp_path, {"game.exe": b"v1"})
    dd.sync(dd.Plan("T", "2", remove_paths=("gone.pak",)), tmp_path)
    assert (tmp_path / "game.exe").read_bytes() == b"v1"


def test_a_listed_path_that_is_a_folder_is_kept(server, tmp_path):  # noqa: F811
    dest = tmp_path / "game"
    (dest / "Folder").mkdir(parents=True)
    (dest / "Folder" / "player.cfg").write_bytes(b"settings")
    dd.sync(dd.Plan("T", "1", remove_paths=("Folder",)), dest)
    assert (dest / "Folder" / "player.cfg").read_bytes() == b"settings"


@pytest.mark.parametrize("bad", ["../outside.txt", "/etc/passwd", "a\\b.pak", ""])
def test_a_remove_path_outside_the_install_is_refused(server, tmp_path, bad):  # noqa: F811
    dest = tmp_path / "game"
    dest.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep me")
    with pytest.raises(dd.DirectError):
        dd.sync(dd.Plan("T", "1", remove_paths=(bad,)), dest)
    assert outside.read_bytes() == b"keep me"


def test_an_unsafe_remove_path_is_refused_before_anything_is_downloaded(server, tmp_path):  # noqa: F811
    z = make_zip({"game.exe": b"v1"})
    srv = server({"/v1.zip": z})
    with pytest.raises(dd.DirectError):
        dd.sync(
            dd.Plan(
                "T",
                "1",
                archives=(_archive(srv, "g-1", z, "/v1.zip"),),
                remove_paths=("../outside.txt",),
            ),
            tmp_path,
        )
    assert srv.requests == []


def test_a_failed_delta_falls_back_to_the_full_zip(server, tmp_path):  # noqa: F811
    full = make_zip({"game.exe": b"full", "Data/all.pak": b"all"})
    srv = server({"/full.zip": full})
    delta = dd.Archive(
        "d-2",
        dd.RemoteFile("d-2.zip", srv.url + "/missing.zip", 100, md5="0" * 32),
        slot="client",
        additive=True,
        stream=True,
    )
    fallback = dd.Plan("T", "2", archives=(_archive(srv, "g-2", full, "/full.zip"),))

    result = dd.sync(
        dd.Plan(
            "T",
            "2",
            archives=(delta,),
            remove_paths=("Old/gone.pak",),
            fallback=fallback,
        ),
        tmp_path,
        workers=1,
    )

    assert (tmp_path / "game.exe").read_bytes() == b"full"
    assert (tmp_path / "Data" / "all.pak").read_bytes() == b"all"
    assert (tmp_path / dd.STATE_DIR / "g-2.done").is_file()
    assert not (tmp_path / dd.STATE_DIR / "d-2.done").exists()
    assert "/missing.zip" in srv.requests and "/full.zip" in srv.requests
    assert result["downloaded"] == 1


def test_a_failing_delete_step_also_falls_back(server, tmp_path):  # noqa: F811
    full = make_zip({"game.exe": b"full"})
    srv = server({"/full.zip": full, "/d2.zip": make_zip({"game.exe": b"delta"})})
    delta = _archive(srv, "d-2", srv.objects["/d2.zip"], "/d2.zip", additive=True)
    # A link at a listed path cannot be deleted through the install's guard.
    (tmp_path / "Old").symlink_to(tmp_path / "elsewhere")
    fallback = dd.Plan("T", "2", archives=(_archive(srv, "g-2", full, "/full.zip"),))

    dd.sync(
        dd.Plan("T", "2", archives=(delta,), remove_paths=("Old/gone.pak",), fallback=fallback),
        tmp_path,
        workers=1,
    )

    assert (tmp_path / "game.exe").read_bytes() == b"full"
    assert "/full.zip" in srv.requests


def test_a_corrupt_delta_zip_also_falls_back(server, tmp_path):  # noqa: F811
    full = make_zip({"game.exe": b"full"})
    broken = b"this is not a zip file"
    srv = server({"/full.zip": full, "/d2.zip": broken})
    delta = _archive(srv, "d-2", broken, "/d2.zip", additive=True)
    fallback = dd.Plan("T", "2", archives=(_archive(srv, "g-2", full, "/full.zip"),))

    dd.sync(dd.Plan("T", "2", archives=(delta,), fallback=fallback), tmp_path, workers=1)

    assert (tmp_path / "game.exe").read_bytes() == b"full"
    assert "/full.zip" in srv.requests


def test_a_cancelled_delta_does_not_try_the_fallback(tmp_path, monkeypatch):
    planned: list[dd.Plan] = []

    def fake_sync(plan, dest, **kwargs):
        planned.append(plan)
        raise Cancelled()

    monkeypatch.setattr(dd, "_sync", fake_sync)
    delta = dd.Plan("T", "2", fallback=dd.Plan("T", "2"))

    with pytest.raises(Cancelled):
        dd.sync(delta, tmp_path / "game", cancel=Cancel())

    assert planned == [delta]


def test_a_cancelled_delta_does_not_fall_back(server, tmp_path):  # noqa: F811
    full = make_zip({"game.exe": b"full"})
    srv = server({"/full.zip": full, "/d2.zip": make_zip({"game.exe": b"delta"})})
    delta = _archive(srv, "d-2", srv.objects["/d2.zip"], "/d2.zip", additive=True)
    fallback = dd.Plan("T", "2", archives=(_archive(srv, "g-2", full, "/full.zip"),))
    cancel = Cancel()
    cancel.cancel()

    with pytest.raises(Cancelled):
        dd.sync(
            dd.Plan("T", "2", archives=(delta,), fallback=fallback),
            tmp_path,
            cancel=cancel,
        )
    assert srv.requests == []
