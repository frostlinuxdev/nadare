# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Gaps found reviewing the 12-04 security sweep (#2232).

A linked ``.nadare`` folder, Sophon package names holding a ``/``, log records whose message
or dict values are not text, signed-URL parameters of other CDNs, and Endfield patch part
names that only ``from_reply`` checked.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import shutil

import pytest
from test_1961_lastdiff import installed  # noqa: F401 - a fixture
from test_endfield_delta_1936 import Setup, _reply
from test_hoyo_voice_packs_1946 import _fetch
from test_predownload_backend import _zzz, calls  # noqa: F401 - calls is a fixture

from nadare.core import directdl as dd
from nadare.core import endfieldpatch, events, kuropatch, lastdiff
from nadare.core import logging as nadare_logging
from nadare.core.backends import BackendError
from nadare.core.sources import hoyo


# ---- 1. a linked .nadare -------------------------------------------------------------------
def _link_state(root, outside):
    """Move ``root/.nadare`` to ``outside`` and leave a link in its place."""
    state = root / dd.STATE_DIR
    if state.exists():
        shutil.move(str(state), str(outside))
    else:
        outside.mkdir(parents=True)
    state.symlink_to(outside, target_is_directory=True)


def test_a_predownload_through_a_linked_state_folder_is_refused(tmp_path, monkeypatch, calls):  # noqa: F811
    backend = _zzz(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    _link_state(backend.install_dir(), outside)
    old = outside / "predownload" / "3.2.0"
    old.mkdir(parents=True)
    (old / "chunk").write_bytes(b"keep")
    with pytest.raises(BackendError, match="symlink"):
        backend.predownload()
    assert (old / "chunk").read_bytes() == b"keep"
    assert calls.predownload == []


@pytest.mark.parametrize("cached", [False, True])
def test_an_update_leaves_the_caches_in_a_linked_state_folder_alone(
    tmp_path,
    monkeypatch,
    calls,  # noqa: F811
    cached,
):
    backend = _zzz(tmp_path, monkeypatch, main="3.4.0")
    if cached:
        backend.predownload()
    outside = tmp_path / "outside"
    _link_state(backend.install_dir(), outside)
    old = outside / "predownload" / "3.2.0"
    old.mkdir(parents=True, exist_ok=True)
    (old / "chunk").write_bytes(b"keep")
    (outside / "predownload.json").write_text("{}")
    # The cache cleanups run after the (here faked) sync: the refusal must come first.
    with pytest.raises(BackendError, match="symlink"):
        backend.update()
    assert (old / "chunk").read_bytes() == b"keep"
    assert (outside / "predownload.json").exists()
    assert calls.sync == []


def test_an_endfield_patch_through_a_linked_state_folder_is_refused(tmp_path):
    s = Setup(tmp_path)
    outside = tmp_path / "outside"
    _link_state(s.root, outside)
    other = outside / endfieldpatch.WORK_DIR / "1.0-1.1"
    other.mkdir(parents=True)
    (other / "part").write_bytes(b"keep")
    with pytest.raises(endfieldpatch.PatchUnavailable, match="symlink"):
        s.apply()
    assert (other / "part").read_bytes() == b"keep"
    assert sorted(p.name for p in (outside / endfieldpatch.WORK_DIR).iterdir()) == ["1.0-1.1"]
    assert s.downloads == []


def test_an_update_through_a_linked_state_folder_is_refused_before_any_patch(
    tmp_path,
    monkeypatch,
    calls,  # noqa: F811
):
    backend = _zzz(tmp_path, monkeypatch, main="3.4.0")
    outside = tmp_path / "outside"
    _link_state(backend.install_dir(), outside)
    staging = outside / kuropatch.STAGING
    staging.mkdir()
    (staging / "part").write_bytes(b"keep")
    with pytest.raises(BackendError, match="symlink"):
        backend.update()
    assert (staging / "part").read_bytes() == b"keep"
    assert calls.sync == []


def test_kuro_patches_refuse_a_linked_state_folder(tmp_path):
    root = tmp_path / "game"
    root.mkdir()
    outside = tmp_path / "outside"
    _link_state(root, outside)
    (outside / kuropatch.STAGING).mkdir()
    (outside / kuropatch.STAGING / "part").write_bytes(b"keep")
    plan = dd.Plan("wuwa", "2.0", exe="Client.exe")
    with pytest.raises(dd.DirectError, match="symlink"):
        kuropatch.apply(kuropatch.PatchPlan(), plan, root)
    assert (outside / kuropatch.STAGING / "part").read_bytes() == b"keep"


def test_object_patches_refuse_a_linked_state_folder(installed, tmp_path):  # noqa: F811
    root, update, _server = installed
    outside = tmp_path / "outside-state"
    _link_state(root, outside)
    (outside / lastdiff.STAGING).mkdir()
    (outside / lastdiff.STAGING / "part").write_bytes(b"keep")
    with pytest.raises(dd.DirectError, match="symlink"):
        lastdiff.apply(update, root)
    assert (outside / lastdiff.STAGING / "part").read_bytes() == b"keep"


# ---- 5. Endfield patch part names ----------------------------------------------------------
@pytest.mark.parametrize("name", ["../../escape", "a/b", "..", ".", "", "a\\b", "a\x00b"])
def test_an_endfield_patch_part_with_a_path_for_a_name_is_refused(tmp_path, name):
    s = Setup(tmp_path)
    first = dataclasses.replace(s.part_files[0], path=name)
    s.info = dataclasses.replace(s.info, parts=(first, *s.part_files[1:]))
    with pytest.raises(endfieldpatch.PatchUnavailable):
        s.apply()
    assert s.downloads == []
    assert not (tmp_path / "escape").exists()
    assert not (s.root / dd.STATE_DIR / endfieldpatch.WORK_DIR).exists()


@pytest.mark.parametrize("which", ["from", "to"])
@pytest.mark.parametrize("version", ["../1", "1/2", "", " 1.6.4"])
def test_from_reply_refuses_either_version_that_is_not_a_plain_name(which, version):
    patch = json.loads(_reply())["patch"]
    versions = {"from": "1.6.4", "to": "1.7.2", which: version}
    with pytest.raises(dd.DirectError, match="plain version name"):
        endfieldpatch.from_reply(patch, versions["from"], versions["to"])


# ---- 2. Sophon package names ---------------------------------------------------------------
def _with_main_tag(tag):
    fetch = _fetch("nap_global")
    for url, body in fetch.routes.items():
        if "getGameBranches" in url:
            branches = json.loads(body)
            branches["data"]["game_branches"][0]["main"]["tag"] = tag
            fetch.routes[url] = json.dumps(branches).encode()
    return fetch


def test_a_hoyo_plan_reads_the_fixture_tag_as_before():
    plan = hoyo.resolve("nap_global", _with_main_tag("2.9.1"))
    assert plan.version == "2.9.1"
    assert all("/" not in pkg.name for pkg in plan.sophon)


@pytest.mark.parametrize("tag", ["2.9/1", "../2.9.1", "2.9.1/x"])
def test_a_hoyo_version_that_is_not_one_name_is_refused(tag):
    with pytest.raises(dd.DirectError):
        hoyo.resolve("nap_global", _with_main_tag(tag))


def test_a_sophon_package_name_holding_a_slash_is_refused():
    build = json.loads(
        _fetch("nap_global").routes[
            next(url for url in _fetch("nap_global").routes if "getBuild" in url)
        ]
    )
    entry = build["data"]["manifests"][0]
    assert hoyo._sophon_package(entry, "zzz-2.9.1-audio-en-us").name == "zzz-2.9.1-audio-en-us"
    with pytest.raises(dd.DirectError):
        hoyo._sophon_package(entry, "zzz-2.9.1-audio-en-us-a/b")


# ---- 3. log records that are not text ------------------------------------------------------
SIGNED = "https://cdn.example.com/a?Signature=SUPERSECRETVALUE123456"


def _filtered(msg, args):
    record = logging.LogRecord("nadare", logging.ERROR, __file__, 1, msg, args, None)
    nadare_logging.MaskingFilter().filter(record)
    return record.getMessage()


def test_an_exception_logged_as_the_message_is_masked():
    text = _filtered(RuntimeError(f"GET {SIGNED}"), None)
    assert "SUPERSECRETVALUE123456" not in text
    assert "cdn.example.com" in text


def test_a_dict_arg_that_is_not_text_is_masked():
    text = _filtered("failed: %(err)s", ({"err": RuntimeError("token=SECRET_TOKEN_XYZ_999")},))
    assert "SECRET_TOKEN_XYZ_999" not in text
    assert text.startswith("failed: ")


def test_numbers_in_dict_args_still_format():
    assert _filtered("%(n)d files, %(r).1f%%", ({"n": 5, "r": 2.25},)) == "5 files, 2.2%"


# ---- 4. signed URLs of other CDNs ----------------------------------------------------------
OSS = (
    "https://cdn.example.com/file.zip?OSSAccessKeyId=LTAI5tAbCdEfGhIj"
    "&x-oss-signature=ab%2Bcd%2Fef%2Bgh%3D&q-signature=1a2b3c4d5e6f7a8b9c0d"
    "&x-goog-signature=0f1e2d3c4b5a69788796&x-goog-credential=svc%40proj.example"
    "&x-oss-security-token=CAISsecretsecret"
)
SECRETS = (
    "LTAI5tAbCdEfGhIj",
    "ab%2Bcd%2Fef%2Bgh%3D",
    "%2Fef",
    "1a2b3c4d5e6f7a8b9c0d",
    "0f1e2d3c4b5a69788796",
    "svc%40proj",
    "CAISsecretsecret",
)


@pytest.mark.parametrize("masker", [events.mask, events.mask_known])
def test_signed_url_parameters_of_other_cdns_are_masked(masker):
    text = masker(f"download failed for {OSS}: timed out")
    for secret in SECRETS:
        assert secret not in text, secret
    assert "cdn.example.com/file.zip" in text
    assert text.endswith("timed out")


def test_a_traceback_continuation_line_masks_them_too():
    text = events.mask_traceback(f"RuntimeError: failed\n    {OSS}")
    for secret in SECRETS:
        assert secret not in text, secret


def test_plain_query_words_stay_readable():
    assert events.mask_known("?quality=high&lang=en-us") == "?quality=high&lang=en-us"
