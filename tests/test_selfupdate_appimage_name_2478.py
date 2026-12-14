# SPDX-License-Identifier: GPL-3.0-or-later
"""#2478: self-update supports renamed AppImages (Gear Lever, extension-less, mixed case)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest
from _appimage_fixture import TEST_APPDIR, appimage_env, make_appimage

from nadare.core import paths, selfupdate

NEW_NAME = "Nadare-0.1.0b39-x86_64.AppImage"
NEWER_NAME = "Nadare-0.1.0b40-x86_64.AppImage"


# ---------------------------------------------------------------------------
# Edge cases 1-3: renamed AppImages are updatable
# ---------------------------------------------------------------------------


def test_case1_gear_lever_lowercase_appimage_is_updatable(tmp_path):
    path = make_appimage(tmp_path / "AppImages" / "nadare.appimage")
    env = appimage_env(path)
    assert selfupdate.why_not_replaceable(env) == ""
    assert selfupdate.appimage_target(env) == path


def test_case2_extensionless_appimage_is_updatable(tmp_path):
    path = make_appimage(tmp_path / "bin" / "nadare")
    env = appimage_env(path)
    assert selfupdate.why_not_replaceable(env) == ""
    assert selfupdate.appimage_target(env) == path


@pytest.mark.parametrize("name", ["Nadare.APPIMAGE", "Nadare.Appimage"])
def test_case3_other_case_appimage_names_are_updatable(tmp_path, name):
    path = make_appimage(tmp_path / name)
    env = appimage_env(path)
    assert selfupdate.why_not_replaceable(env) == ""
    assert selfupdate.appimage_target(env) == path


# ---------------------------------------------------------------------------
# Edge case 4: .AppImage name without type-2 AppImage magic is refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        b"#!/bin/sh\necho hi\n",
        b"\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00rest",  # plain ELF
        b"\x7fELF\x02\x01\x01\x00AI\x01\x00\x00\x00\x00\x00rest",  # type-1 magic
        b"\x7fELF",  # too short
        b"",
    ],
)
def test_case4_non_appimage_bytes_with_appimage_name_refused(tmp_path, content):
    path = tmp_path / "Nadare-0.1.0b38-x86_64.AppImage"
    path.write_bytes(content)
    path.chmod(0o755)
    env = appimage_env(path)
    assert selfupdate.why_not_replaceable(env) == selfupdate.NOT_APPIMAGE
    assert selfupdate.appimage_target(env) is None


# ---------------------------------------------------------------------------
# Edge case 5: bad $APPIMAGE values never raise and are refused
# ---------------------------------------------------------------------------


def test_case5_invalid_appimage_env_refused_without_exception(tmp_path):
    assert selfupdate.why_not_replaceable({}) == selfupdate.NOT_APPIMAGE
    assert (
        selfupdate.why_not_replaceable({"APPIMAGE": "", "APPDIR": TEST_APPDIR})
        == selfupdate.NOT_APPIMAGE
    )
    assert (
        selfupdate.why_not_replaceable(
            {"APPIMAGE": "relative/nadare.appimage", "APPDIR": TEST_APPDIR}
        )
        == selfupdate.NOT_APPIMAGE
    )
    assert (
        selfupdate.why_not_replaceable(
            {"APPIMAGE": str(tmp_path / "missing"), "APPDIR": TEST_APPDIR}
        )
        == selfupdate.NOT_APPIMAGE
    )
    folder = tmp_path / "adir"
    folder.mkdir()
    assert (
        selfupdate.why_not_replaceable({"APPIMAGE": str(folder), "APPDIR": TEST_APPDIR})
        == selfupdate.NOT_APPIMAGE
    )


def test_case5_unreadable_appimage_refused_without_exception(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can read mode 0000")
    path = make_appimage(tmp_path / "nadare.appimage")
    path.chmod(0o000)
    try:
        assert selfupdate.why_not_replaceable(appimage_env(path)) == selfupdate.NOT_APPIMAGE
    finally:
        path.chmod(0o755)


# ---------------------------------------------------------------------------
# Edge case 6: $APPIMAGE is a symlink
# ---------------------------------------------------------------------------


def test_case6_symlink_resolves_to_real_file_and_checks_real_folder(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    apps = tmp_path / "Applications"
    real = make_appimage(apps / "Nadare-0.1.0b38-x86_64.AppImage")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    link = bindir / "nadare"
    link.symlink_to(real)

    # Real folder is writable/owned, even if link's parent is read-only.
    bindir.chmod(0o555)
    try:
        assert selfupdate.why_not_replaceable(appimage_env(link)) == ""
        assert selfupdate.appimage_target(appimage_env(link)) == real.resolve()
    finally:
        bindir.chmod(0o755)

    # Real folder is not writable -> NOT_WRITABLE even though link's parent is writable.
    apps.chmod(0o555)
    try:
        assert selfupdate.why_not_replaceable(appimage_env(link)) == selfupdate.NOT_WRITABLE
        assert selfupdate.appimage_target(appimage_env(link)) is None
    finally:
        apps.chmod(0o755)

    # Real folder is shared -> SHARED_FOLDER even though link's parent is private.
    apps.chmod(0o777)
    try:
        assert selfupdate.why_not_replaceable(appimage_env(link)) == selfupdate.SHARED_FOLDER
    finally:
        apps.chmod(0o755)


def test_case6_broken_symlink_is_refused(tmp_path):
    link = tmp_path / "nadare"
    link.symlink_to(tmp_path / "missing.appimage")
    assert selfupdate.why_not_replaceable(appimage_env(link)) == selfupdate.NOT_APPIMAGE


# ---------------------------------------------------------------------------
# Edge case 7: stale $APPIMAGE without matching $APPDIR
# ---------------------------------------------------------------------------


def test_case7_stale_appimage_without_matching_appdir_refused(tmp_path, monkeypatch):
    path = make_appimage(tmp_path / "nadare.appimage")
    # Missing or empty APPDIR
    assert selfupdate.why_not_replaceable({"APPIMAGE": str(path)}) == selfupdate.NOT_APPIMAGE
    assert (
        selfupdate.why_not_replaceable({"APPIMAGE": str(path), "APPDIR": ""})
        == selfupdate.NOT_APPIMAGE
    )
    assert (
        selfupdate.why_not_replaceable({"APPIMAGE": str(path), "APPDIR": "rel"})
        == selfupdate.NOT_APPIMAGE
    )

    # Code lives under fake_appdir, not other_appdir
    fake_appdir = tmp_path / "mount_nadare"
    fake_code = fake_appdir / "usr" / "lib" / "nadare" / "core" / "selfupdate.py"
    fake_code.parent.mkdir(parents=True)
    fake_code.write_text("# code", encoding="utf-8")
    other_appdir = tmp_path / "mount_other"
    other_appdir.mkdir()

    monkeypatch.setattr(selfupdate, "_code_path", lambda: fake_code)
    assert (
        selfupdate.why_not_replaceable({"APPIMAGE": str(path), "APPDIR": str(other_appdir)})
        == selfupdate.NOT_APPIMAGE
    )
    assert selfupdate.why_not_replaceable({"APPIMAGE": str(path), "APPDIR": str(fake_appdir)}) == ""


# ---------------------------------------------------------------------------
# Edge case 8: folder/file permissions on renamed AppImage
# ---------------------------------------------------------------------------


def test_case8_permissions_still_enforced_for_renamed_appimage(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    folder = tmp_path / "apps"
    path = make_appimage(folder / "nadare.appimage")

    folder.chmod(0o555)
    try:
        assert selfupdate.why_not_replaceable(appimage_env(path)) == selfupdate.NOT_WRITABLE
    finally:
        folder.chmod(0o755)

    folder.chmod(0o777)
    try:
        assert selfupdate.why_not_replaceable(appimage_env(path)) == selfupdate.SHARED_FOLDER
    finally:
        folder.chmod(0o755)

    real_uid = os.stat(path).st_uid
    monkeypatch.setattr(selfupdate.os, "getuid", lambda: real_uid + 1)
    assert selfupdate.why_not_replaceable(appimage_env(path)) == selfupdate.SHARED_FOLDER


# ---------------------------------------------------------------------------
# Edge case 9: managed / non-x86_64 still refused
# ---------------------------------------------------------------------------


def test_case9_managed_and_non_x86_64_still_refused(tmp_path, monkeypatch):
    path = make_appimage(tmp_path / "nadare.appimage")
    assert (
        selfupdate.why_not_replaceable(appimage_env(path, NADARE_MANAGED_UPDATES="1"))
        == selfupdate.MANAGED
    )

    monkeypatch.setattr(selfupdate.sandbox, "in_flatpak", lambda: True)
    assert selfupdate.why_not_replaceable(appimage_env(path)) == selfupdate.MANAGED
    monkeypatch.setattr(selfupdate.sandbox, "in_flatpak", lambda: False)

    monkeypatch.setattr(selfupdate.channel, "is_unstable", lambda: True)
    assert selfupdate.why_not_replaceable(appimage_env(path)) == selfupdate.MANAGED
    monkeypatch.setattr(selfupdate.channel, "is_unstable", lambda: False)

    monkeypatch.setattr(selfupdate.platform, "machine", lambda: "aarch64")
    assert selfupdate.why_not_replaceable(appimage_env(path)) == selfupdate.NOT_APPIMAGE


# ---------------------------------------------------------------------------
# Edge case 10 & 11: _install_name and in-place replacement vs .AppImage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current_name", "expected_name"),
    [
        ("nadare.appimage", "nadare.appimage"),
        ("nadare", "nadare"),
        ("Nadare.APPIMAGE", "Nadare.APPIMAGE"),
        ("Nadare.Appimage", "Nadare.Appimage"),
        ("Nadare-0.1.0b38-x86_64.AppImage", NEW_NAME),
        ("custom.AppImage", NEW_NAME),
        ("Nadare-old.AppImage", NEW_NAME),
    ],
)
def test_install_name_decision(current_name, expected_name):
    assert selfupdate._install_name(Path("/tmp") / current_name, NEW_NAME) == expected_name


def test_case10_inplace_replacement_and_restart_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "state_dir", lambda: tmp_path / "state")
    apps = tmp_path / "AppImages"
    old = make_appimage(apps / "nadare.appimage", body=b"b38")
    old_bytes = old.read_bytes()

    new_bytes = b"\x7fELF\x02\x01\x01\x00AI\x02\x00\x00\x00\x00\x00b39"
    sha = hashlib.sha256(new_bytes).hexdigest()
    incoming = tmp_path / ".Nadare-0.1.0b39-x86_64.AppImage.download"
    incoming.write_bytes(new_bytes)
    incoming.chmod(0o644)

    dest = selfupdate.install_update(incoming, old, NEW_NAME, sha256=sha)
    assert dest == old
    assert not old.is_symlink()
    assert old.read_bytes() == new_bytes
    assert stat.S_IMODE(old.stat().st_mode) == 0o755
    assert not (apps / NEW_NAME).exists()

    backup = apps / "nadare.appimage.previous"
    assert backup.read_bytes() == old_bytes
    receipt = json.loads((paths.state_dir() / selfupdate.RECEIPT).read_text(encoding="utf-8"))
    assert receipt == {"backup": str(backup), "new": str(old)}

    # Restart command starts the installed file (nadare.appimage).
    argv, _clean = selfupdate.restart_command(dest, {"APPIMAGE": str(old), "APPDIR": TEST_APPDIR})
    assert argv[3] == str(old)

    # Sha256 mismatch refuses and leaves old file intact.
    bad = tmp_path / ".bad"
    bad.write_bytes(b"tampered")
    with pytest.raises(selfupdate.SelfUpdateError, match="changed"):
        selfupdate.install_update(bad, old, NEW_NAME, sha256=sha)
    assert old.read_bytes() == new_bytes

    # Failure during replace leaves old file intact and no temp file/link.
    def fail_replace(_src, _dst):
        raise OSError("disk error")

    monkeypatch.setattr(selfupdate.os, "replace", fail_replace)
    incoming2 = apps / ".incoming2"
    incoming2.write_bytes(b"v40")
    with pytest.raises(selfupdate.SelfUpdateError):
        selfupdate.install_update(incoming2, old, NEW_NAME)
    assert old.read_bytes() == new_bytes and not old.is_symlink()


# ---------------------------------------------------------------------------
# Edge case 12: cleanup never touches other apps in ~/AppImages
# ---------------------------------------------------------------------------


def test_case12_cleanup_and_parts_never_touch_other_apps(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "state_dir", lambda: tmp_path / "state")
    apps = tmp_path / "AppImages"
    apps.mkdir()
    other_app = apps / "other-tool.appimage"
    other_app.write_bytes(b"other-app")
    other_part = apps / "other-tool.appimage.download.part"
    other_part.write_bytes(b"other-part")
    stale_nadare_part = apps / ".Nadare-0.1.0b37-x86_64.AppImage.download.part"
    stale_nadare_part.write_bytes(b"stale")
    keep_part = apps / ".Nadare-0.1.0b39-x86_64.AppImage.download.part"
    keep_part.write_bytes(b"current")

    selfupdate.drop_other_parts(apps, keep_part)
    assert not stale_nadare_part.exists()
    assert keep_part.exists()
    assert other_app.exists()
    assert other_part.exists()

    nadare = make_appimage(apps / "nadare.appimage", body=b"b38")
    incoming = apps / ".incoming"
    incoming.write_bytes(b"b39")
    dest = selfupdate.install_update(incoming, nadare, NEW_NAME)
    selfupdate.cleanup_previous(dest)
    assert other_app.exists() and other_part.exists()
    assert (apps / "nadare.appimage.previous").exists()


# ---------------------------------------------------------------------------
# Edge case 13: second update after first in-place one (b38 -> b39 -> b40)
# ---------------------------------------------------------------------------


def test_case13_second_inplace_update_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "state_dir", lambda: tmp_path / "state")
    apps = tmp_path / "AppImages"
    nadare = make_appimage(apps / "nadare.appimage", body=b"b38")
    v38 = nadare.read_bytes()

    v39 = b"\x7fELF\x02\x01\x01\x00AI\x02\x00\x00\x00\x00\x00b39"
    in1 = apps / ".in1"
    in1.write_bytes(v39)
    dest1 = selfupdate.install_update(in1, nadare, NEW_NAME, sha256=hashlib.sha256(v39).hexdigest())
    assert dest1 == nadare and nadare.read_bytes() == v39
    assert (apps / "nadare.appimage.previous").read_bytes() == v38
    selfupdate.cleanup_previous(dest1)

    v40 = b"\x7fELF\x02\x01\x01\x00AI\x02\x00\x00\x00\x00\x00b40"
    in2 = apps / ".in2"
    in2.write_bytes(v40)
    dest2 = selfupdate.install_update(
        in2, nadare, NEWER_NAME, sha256=hashlib.sha256(v40).hexdigest()
    )
    assert dest2 == nadare and nadare.read_bytes() == v40
    assert (apps / "nadare.appimage.previous").read_bytes() == v39
    assert not (apps / NEW_NAME).exists()
    assert not (apps / NEWER_NAME).exists()


# ---------------------------------------------------------------------------
# Edge case 14: download_only_reason for NOT_APPIMAGE stays true
# ---------------------------------------------------------------------------


def test_case14_download_only_reason_for_not_appimage(tmp_path):
    short, detail = selfupdate.download_only_reason(selfupdate.NOT_APPIMAGE, tmp_path / "nadare")
    assert "not running as an AppImage" in short
    assert "release page" in detail
