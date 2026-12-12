# SPDX-License-Identifier: GPL-3.0-or-later
"""WuWa's fonts without winetricks, inside the Flatpak (#2400).

The runner's WuWa fix installs ``sourcehansans``, ``fakechinese`` and ``corefonts`` through
winetricks. Under WoW64 on the direct (Sandbox) path winetricks drops ``WINEARCH`` and its
32-bit regedit fails, so Nadare puts the fonts in the prefix itself and records the verbs in
the prefix's ``winetricks.log``: the fix then finds them installed and runs no winetricks.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from nadare.core import prefixfonts

TTC = b"ttcf fake font collection"


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SourceHanSans.ttc", TTC)
        zf.writestr("LICENSE.txt", "OFL")
    return buf.getvalue()


@pytest.fixture
def fake_source(monkeypatch):
    data = _zip_bytes()
    monkeypatch.setattr(prefixfonts, "SOURCE_HAN_SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(prefixfonts, "SOURCE_HAN_SIZE", len(data))
    calls: list[str] = []

    def fetch(url, dest, sha256, size):
        calls.append(url)
        assert sha256 == hashlib.sha256(data).hexdigest() and size == len(data)
        Path(dest).write_bytes(data)

    return fetch, calls


def _prefix(tmp_path: Path) -> Path:
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "windows" / "Fonts").mkdir(parents=True)
    (pfx / "user.reg").write_text("WINE REGISTRY Version 2\n;; All keys relative to \\\\User\n")
    return pfx


def _run(pfx, tmp_path, fetch, *, busy=False):
    return prefixfonts.ensure_cjk_fonts(
        pfx, cache=tmp_path / "cache", fetch=fetch, busy=lambda prefix: busy
    )


def _log(pfx: Path, name: str = "winetricks.log") -> list[str]:
    path = pfx / name
    return path.read_text().split() if path.exists() else []


def test_the_fonts_go_into_the_prefix_and_the_verbs_are_recorded(tmp_path, fake_source):
    fetch, calls = fake_source
    pfx = _prefix(tmp_path)
    done = _run(pfx, tmp_path, fetch)
    assert (pfx / "drive_c" / "windows" / "Fonts" / "sourcehansans.ttc").read_bytes() == TTC
    assert _log(pfx) == ["sourcehansans", "fakechinese"]
    assert _log(pfx, "winetricks.log.forced") == ["corefonts"]
    assert set(done) == {"sourcehansans", "fakechinese", "corefonts"}
    assert calls == [prefixfonts.SOURCE_HAN_URL]


def test_the_chinese_font_names_point_at_source_han_sans(tmp_path, fake_source):
    fetch, _calls = fake_source
    pfx = _prefix(tmp_path)
    _run(pfx, tmp_path, fetch)
    text = (pfx / "user.reg").read_text()
    assert "[Software\\\\Wine\\\\Fonts\\\\Replacements]" in text
    assert '"SimSun"="Source Han Sans SC"' in text
    assert '"Microsoft YaHei"="Source Han Sans SC"' in text
    assert '"MingLiU"="Source Han Sans TC"' in text


def test_the_url_and_checksum_are_the_ones_winetricks_pins():
    assert prefixfonts.SOURCE_HAN_URL == (
        "https://github.com/adobe-fonts/source-han-sans/releases/download/2.004R/"
        "SourceHanSans.ttc.zip"
    )
    assert prefixfonts.SOURCE_HAN_SHA256 == (
        "6f59118a9adda5a7fe4e9e6bb538309f7e1d3c5411f9a9d32af32a79501b7e4f"
    )


def test_a_second_run_downloads_nothing_and_writes_nothing(tmp_path, fake_source):
    fetch, calls = fake_source
    pfx = _prefix(tmp_path)
    _run(pfx, tmp_path, fetch)
    before = (pfx / "user.reg").read_text()
    assert _run(pfx, tmp_path, fetch) == []
    assert calls == [prefixfonts.SOURCE_HAN_URL]
    assert (pfx / "user.reg").read_text() == before
    assert _log(pfx) == ["sourcehansans", "fakechinese"]


def test_the_download_is_removed_after_use(tmp_path, fake_source):
    fetch, _calls = fake_source
    pfx = _prefix(tmp_path)
    _run(pfx, tmp_path, fetch)
    assert not any((tmp_path / "cache").glob("*.zip"))


def test_a_prefix_proton_has_not_made_yet_is_left_alone(tmp_path, fake_source):
    fetch, calls = fake_source
    pfx = tmp_path / "pfx"
    assert _run(pfx, tmp_path, fetch) == []
    assert calls == [] and not pfx.exists()


def test_a_running_prefix_is_left_alone(tmp_path, fake_source):
    # A running wineserver writes its own copy of user.reg back over any change.
    fetch, calls = fake_source
    pfx = _prefix(tmp_path)
    assert _run(pfx, tmp_path, fetch, busy=True) == []
    assert calls == [] and _log(pfx) == []


def test_a_failed_download_records_nothing_about_the_fonts(tmp_path):
    pfx = _prefix(tmp_path)

    def fetch(url, dest, sha256, size):
        raise OSError("offline")

    with pytest.raises(OSError):
        _run(pfx, tmp_path, fetch)
    assert "sourcehansans" not in _log(pfx) and "fakechinese" not in _log(pfx)
    assert not (pfx / "drive_c" / "windows" / "Fonts" / "sourcehansans.ttc").exists()


def test_verbs_winetricks_already_installed_are_kept(tmp_path, fake_source):
    fetch, calls = fake_source
    pfx = _prefix(tmp_path)
    (pfx / "drive_c" / "windows" / "Fonts" / "sourcehansans.ttc").write_bytes(b"real")
    (pfx / "winetricks.log").write_text("sourcehansans\nfakechinese\ncorefonts\n")
    assert _run(pfx, tmp_path, fetch) == []
    assert calls == []
    assert (pfx / "drive_c" / "windows" / "Fonts" / "sourcehansans.ttc").read_bytes() == b"real"


def test_a_linked_font_file_is_replaced_not_followed(tmp_path, fake_source):
    # The prefix is game-writable: a link at the font's place must not send the write elsewhere.
    fetch, _calls = fake_source
    pfx = _prefix(tmp_path)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"keep")
    (pfx / "drive_c" / "windows" / "Fonts" / "sourcehansans.ttc").symlink_to(outside)
    _run(pfx, tmp_path, fetch)
    assert outside.read_bytes() == b"keep"
    font = pfx / "drive_c" / "windows" / "Fonts" / "sourcehansans.ttc"
    assert not font.is_symlink() and font.read_bytes() == TTC


def test_a_zip_without_the_font_records_nothing(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("other.txt", "x")
    data = buf.getvalue()
    monkeypatch.setattr(prefixfonts, "SOURCE_HAN_SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(prefixfonts, "SOURCE_HAN_SIZE", len(data))
    pfx = _prefix(tmp_path)

    def fetch(url, dest, sha256, size):
        Path(dest).write_bytes(data)

    with pytest.raises(OSError):
        _run(pfx, tmp_path, fetch)
    assert "sourcehansans" not in _log(pfx)


# ---------------------------------------------------------------------------
# WuWa's launch adds the fonts inside the Flatpak
# ---------------------------------------------------------------------------
def _wuwa(tmp_path, monkeypatch, *, flatpak: bool):
    from _backend_helpers import make_context

    from nadare.backends import direct
    from nadare.core import flatpakgl

    values = {"install_dir": str(tmp_path / "wuwa"), "prefix": str(tmp_path / "prefix")}
    backend = direct.WutheringWavesBackend(make_context(tmp_path, "direct-wuwa", values))
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: flatpak)
    calls = []
    monkeypatch.setattr(
        prefixfonts, "ensure_cjk_fonts", lambda prefix, **k: calls.append(Path(prefix)) or []
    )
    return backend, calls


def test_the_wuwa_launch_adds_the_fonts_inside_the_flatpak(tmp_path, monkeypatch):
    backend, calls = _wuwa(tmp_path, monkeypatch, flatpak=True)
    backend._ensure_sign_in_runtime()
    assert calls == [backend.prefix()]


def test_outside_the_flatpak_winetricks_still_does_it(tmp_path, monkeypatch):
    backend, calls = _wuwa(tmp_path, monkeypatch, flatpak=False)
    backend._ensure_sign_in_runtime()
    assert calls == []


def test_a_font_failure_never_stops_the_launch(tmp_path, monkeypatch):
    backend, _calls = _wuwa(tmp_path, monkeypatch, flatpak=True)

    def boom(prefix, **k):
        raise OSError("offline")

    monkeypatch.setattr(prefixfonts, "ensure_cjk_fonts", boom)
    backend._ensure_sign_in_runtime()  # no exception
