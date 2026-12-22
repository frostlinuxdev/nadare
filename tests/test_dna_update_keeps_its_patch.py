# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A Duet Night Abyss update whose patch did not arrive must not become a full download (#2815)."""

from __future__ import annotations

import errno

import pytest
from _backend_helpers import make_context

from nadare.backends.direct import DnaBackend
from nadare.core import directdl as dd
from nadare.core.backends import BackendError
from nadare.core.download import DownloadError, HTTPStatusError, IntegrityError


def _chained(cause: BaseException) -> dd.DirectError:
    error = dd.DirectError(f"download failed: {cause}")
    error.__cause__ = cause
    return error


def _lost_connection() -> DownloadError:
    error = DownloadError("giving up after 5 tries")
    error.__cause__ = ConnectionResetError("reset")
    return error


@pytest.fixture
def game(tmp_path, monkeypatch):
    backend = DnaBackend(make_context(tmp_path, "direct-dna", {}))
    install = backend.install_dir()
    install.mkdir(parents=True)
    (install / "EM.exe").write_bytes(b"MZ")
    backend._write_version_file("1.7 (17002)", "dna")
    asked: list[str | None] = []

    def resolve(fetch=None, *, installed_build=None):
        asked.append(installed_build)
        extra = {"incremental": True} if installed_build else {}
        return dd.Plan("dna", "1.8 (18001)", exe="EM.exe", extra=extra)

    monkeypatch.setattr(DnaBackend, "plan_factory", staticmethod(resolve))

    def failing(cause: BaseException):
        def sync(plan, *args, **kwargs):
            if plan.extra.get("incremental"):
                raise _chained(cause)
            return {"downloaded": 0, "skipped": 0}

        monkeypatch.setattr(dd, "sync", sync)
        return backend, asked

    return failing


@pytest.mark.parametrize(
    "cause",
    [
        _lost_connection(),
        HTTPStatusError("HTTP 503", status=503),
        OSError(errno.ENOSPC, "No space left on device"),
    ],
    ids=["connection lost", "server down", "disk full"],
)
def test_a_failure_that_passes_keeps_the_small_patch(game, cause):
    backend, asked = game(cause)
    with pytest.raises(BackendError):
        backend.update()
    assert asked == ["17002"]
    assert backend.plan_kwargs() == {"installed_build": "17002"}  # the next try patches too


@pytest.mark.parametrize(
    "cause",
    [HTTPStatusError("HTTP 404", status=404), IntegrityError("wrong hash"), ValueError("bad diff")],
    ids=["patch gone", "patch damaged", "patch does not fit"],
)
def test_a_patch_that_can_never_work_is_replaced_by_the_full_download(game, cause):
    backend, asked = game(cause)
    backend.update()
    assert asked == ["17002", None]
