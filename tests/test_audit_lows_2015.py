# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 leftovers (#2015): the bundled 7-Zip comes first, and self-update cleanup only
removes the backup its receipt names.

P03 F7: any ``7z`` on PATH was used before the digest-pinned, RAR-free bundled build, so an
unchecked binary unpacked game installers whenever one was installed. The bundled build is now
used whenever it is present and its digest matches; PATH is only the fallback.

P08 F5: ``cleanup_previous`` ran the receipt step (#1478) and then deleted every other
``Nadare-*.AppImage.previous`` in the folder by name anyway. Only the recorded backup goes now.
"""

from __future__ import annotations

import hashlib

from nadare.core import paths, selfupdate, sevenzip

# --- P03 F7: bundled 7-Zip before PATH --------------------------------------------------------


def _bundled(tmp_path):
    src = tmp_path / "7zzs"
    src.write_bytes(b"trusted test executable")
    return src, hashlib.sha256(src.read_bytes()).hexdigest()


def test_find_prefers_the_verified_bundled_build_over_a_7z_on_path(tmp_path):
    src, digest = _bundled(tmp_path)
    src.chmod(0o755)
    found = sevenzip.find(
        which=lambda name: f"/usr/bin/{name}",
        bundled=src,
        expected_sha256=digest,
        cache_dir=lambda: tmp_path / "cache",
        run=lambda *a, **k: None,
    )
    assert found == str(src)


def test_find_falls_back_to_path_when_the_bundled_build_fails_its_digest(tmp_path):
    src, _digest = _bundled(tmp_path)
    found = sevenzip.find(
        which=lambda name: f"/usr/bin/{name}",
        bundled=src,
        expected_sha256="0" * 64,
        cache_dir=lambda: tmp_path / "cache",
    )
    assert found == "/usr/bin/7z"
    assert not (tmp_path / "cache").exists()


def test_find_falls_back_to_path_when_there_is_no_bundled_build(tmp_path):
    found = sevenzip.find(
        which=lambda name: "/usr/bin/7zz" if name == "7zz" else None,
        bundled=tmp_path / "absent",
        cache_dir=lambda: tmp_path / "cache",
    )
    assert found == "/usr/bin/7zz"


def test_find_falls_back_to_path_when_the_bundled_build_cannot_be_used(tmp_path):
    """Verified but not runnable in place (noexec) and no cache to copy it to: PATH, no crash."""
    src, digest = _bundled(tmp_path)
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the cache folder should be")
    found = sevenzip.find(
        which=lambda name: f"/usr/bin/{name}",
        bundled=src,
        expected_sha256=digest,
        cache_dir=lambda: blocked,
    )
    assert found == "/usr/bin/7z"


def test_describe_names_the_bundled_build_even_with_a_7z_on_path(tmp_path, monkeypatch):
    src, digest = _bundled(tmp_path)
    monkeypatch.setattr(sevenzip, "BUNDLED_SHA256", digest)
    kind, where = sevenzip.describe(which=lambda name: f"/usr/bin/{name}", bundled=src)
    assert (kind, where) == ("bundled", str(src))


def test_describe_names_path_when_the_bundled_build_fails_its_digest(tmp_path):
    src, _digest = _bundled(tmp_path)  # a fake file never matches the real pin
    kind, where = sevenzip.describe(which=lambda name: f"/usr/bin/{name}", bundled=src)
    assert (kind, where) == ("system", "/usr/bin/7z")


# --- P08 F5: cleanup removes only the recorded backup ------------------------------------------

NEW = "Nadare-0.1.0b30-x86_64.AppImage"


def test_cleanup_leaves_backups_the_receipt_does_not_name(tmp_path):
    old = tmp_path / "Nadare-0.1.0b29-x86_64.AppImage"
    old.write_bytes(b"old")
    incoming = tmp_path / ".incoming"
    incoming.write_bytes(b"new")
    dest = selfupdate.install_update(incoming, old, NEW)
    recorded = old.with_name(old.name + selfupdate.BACKUP_SUFFIX)
    stray = tmp_path / ("Nadare-0.1.0b12-x86_64.AppImage" + selfupdate.BACKUP_SUFFIX)
    stray.write_bytes(b"a file this update did not make")

    selfupdate.cleanup_previous(dest)

    assert not recorded.exists()
    assert stray.exists()


def test_cleanup_without_a_receipt_removes_nothing(tmp_path):
    running = tmp_path / NEW
    running.write_bytes(b"new")
    stray = tmp_path / ("Nadare-0.1.0b19-x86_64.AppImage" + selfupdate.BACKUP_SUFFIX)
    stray.write_bytes(b"old")
    assert not (paths.state_dir() / selfupdate.RECEIPT).exists()

    selfupdate.cleanup_previous(running)

    assert stray.exists()
