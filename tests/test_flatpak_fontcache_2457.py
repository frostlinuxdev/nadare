# SPDX-License-Identifier: GPL-3.0-or-later
"""#2457: inside the Flatpak, fontconfig must not read the host user's font cache.

The 26.08 runtime's ``50-flatpak.conf`` adds ``/run/host/user-fonts-cache`` (the host's
``~/.cache/fontconfig``) as a cache directory. Other programs on the host (Chrome 154 bundles
its own fontconfig) write ``.cache-12`` files there that the runtime's fontconfig 2.18 loads.
A cached font without a charset then crashes Qt 6.11 in ``FcCharSetHasChar`` at start.
Nadare writes its own copy of the runtime configuration without that one line.
"""

from __future__ import annotations

import importlib.util
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from nadare.core import flatpakfonts, launchenv

FONTS_CONF = """<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
\t<dir>/usr/share/fonts</dir>
\t<dir prefix="xdg">fonts</dir>
\t<include ignore_missing="yes">conf.d</include>
\t<cachedir>/usr/lib/fontconfig/cache</cachedir>
\t<cachedir prefix="xdg">fontconfig</cachedir>
</fontconfig>
"""

FLATPAK_CONF = """<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
        <cachedir>/usr/lib/fontconfig/cache</cachedir>
        <dir>/app/share/fonts</dir>
        <cachedir>/app/cache/fontconfig</cachedir>
        <include ignore_missing="yes">/app/etc/fonts/local.conf</include>
        <dir>/run/host/fonts</dir>
        <dir>/run/host/local-fonts</dir>
        <dir>/run/host/user-fonts</dir>
        <cachedir prefix="xdg">fontconfig</cachedir>
        <cachedir>/run/host/fonts-cache</cachedir>
        <cachedir>/run/host/user-fonts-cache</cachedir>
        <include>/run/host/font-dirs.xml</include>
</fontconfig>
"""

RULE = '<?xml version="1.0"?>\n<fontconfig/>\n'


def _etc(tmp_path: Path, *, fonts: str = FONTS_CONF, flatpak: str | None = FLATPAK_CONF) -> Path:
    etc = tmp_path / "etc-fonts"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "fonts.conf").write_text(fonts)
    for name in ("60-latin.conf", "10-hinting-slight.conf", "50-user.conf", "README"):
        (etc / "conf.d" / name).write_text(RULE)
    if flatpak is not None:
        (etc / "conf.d" / "50-flatpak.conf").write_text(flatpak)
    return etc


def _includes(path: Path) -> list[str]:
    return [node.text or "" for node in ET.parse(path).getroot().iter("include")]


def test_config_drops_only_the_host_user_cache(tmp_path: Path) -> None:
    etc = _etc(tmp_path)
    conf = flatpakfonts.build_config(etc, tmp_path / "own")
    assert conf is not None
    own_flatpak = tmp_path / "own" / "50-flatpak.conf"
    assert _includes(conf) == [
        str(etc / "conf.d" / "10-hinting-slight.conf"),
        str(own_flatpak),
        str(etc / "conf.d" / "50-user.conf"),
        str(etc / "conf.d" / "60-latin.conf"),
    ]
    text = own_flatpak.read_text()
    assert "/run/host/user-fonts-cache" not in text
    kept = [line for line in FLATPAK_CONF.splitlines() if "user-fonts-cache" not in line]
    assert text.splitlines() == kept
    root = ET.parse(conf).getroot()
    assert [n.text for n in root.iter("cachedir")] == [
        "/usr/lib/fontconfig/cache",
        "fontconfig",
    ]
    assert [n.text for n in root.iter("dir")] == ["/usr/share/fonts", "fonts"]


def test_config_rebuilt_on_every_start(tmp_path: Path) -> None:
    etc = _etc(tmp_path)
    flatpakfonts.build_config(etc, tmp_path / "own")
    (etc / "conf.d" / "70-new.conf").write_text(RULE)
    conf = flatpakfonts.build_config(etc, tmp_path / "own")
    assert conf is not None
    assert _includes(conf)[-1] == str(etc / "conf.d" / "70-new.conf")


@pytest.mark.parametrize(
    "fonts,flatpak",
    [
        (FONTS_CONF.replace("conf.d</include>", "elsewhere</include>"), FLATPAK_CONF),
        (FONTS_CONF, None),
        (FONTS_CONF, FLATPAK_CONF.replace("<cachedir>/run/host/user-fonts-cache</cachedir>", "")),
    ],
    ids=["no-conf.d-include", "no-flatpak-rule", "no-host-user-cache"],
)
def test_unexpected_runtime_layout_keeps_the_runtime_config(
    tmp_path: Path, fonts: str, flatpak: str | None
) -> None:
    etc = _etc(tmp_path, fonts=fonts, flatpak=flatpak)
    assert flatpakfonts.build_config(etc, tmp_path / "own") is None


def test_sets_fontconfig_file_inside_flatpak(tmp_path: Path) -> None:
    etc = _etc(tmp_path)
    env: dict[str, str] = {"XDG_CACHE_HOME": str(tmp_path / "cache")}
    conf = flatpakfonts.use_app_font_cache(etc=etc, env=env, in_flatpak=True)
    assert conf is not None
    assert env["FONTCONFIG_FILE"] == str(conf)
    assert conf.is_relative_to(tmp_path / "cache")


def test_outside_flatpak_changes_nothing(tmp_path: Path) -> None:
    env: dict[str, str] = {"XDG_CACHE_HOME": str(tmp_path / "cache")}
    assert flatpakfonts.use_app_font_cache(etc=_etc(tmp_path), env=env, in_flatpak=False) is None
    assert "FONTCONFIG_FILE" not in env


def test_users_own_fontconfig_file_wins(tmp_path: Path) -> None:
    env = {"XDG_CACHE_HOME": str(tmp_path / "cache"), "FONTCONFIG_FILE": "/mine.conf"}
    assert flatpakfonts.use_app_font_cache(etc=_etc(tmp_path), env=env, in_flatpak=True) is None
    assert env["FONTCONFIG_FILE"] == "/mine.conf"


def test_failure_never_raises_and_keeps_runtime_config(tmp_path: Path) -> None:
    blocker = tmp_path / "cache"
    blocker.write_text("not a folder")
    env = {"XDG_CACHE_HOME": str(blocker)}
    assert flatpakfonts.use_app_font_cache(etc=_etc(tmp_path), env=env, in_flatpak=True) is None
    assert "FONTCONFIG_FILE" not in env
    env = {"XDG_CACHE_HOME": str(tmp_path / "c2")}
    missing = tmp_path / "missing"
    assert flatpakfonts.use_app_font_cache(etc=missing, env=env, in_flatpak=True) is None
    assert "FONTCONFIG_FILE" not in env


def test_games_do_not_inherit_nadares_font_config() -> None:
    env = launchenv.inherit({"FONTCONFIG_FILE": "/x/fonts.conf", "HOME": "/home/u"})
    assert "FONTCONFIG_FILE" not in env


def test_frozen_entry_sets_it_before_qt(monkeypatch: pytest.MonkeyPatch) -> None:
    entry_path = Path(__file__).resolve().parents[1] / "packaging" / "nadare_entry.py"
    spec = importlib.util.spec_from_file_location("nadare_entry_fontcache", entry_path)
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    order: list[str] = []

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("nadare.core.process.restore_host_env", lambda: order.append("env"))
    monkeypatch.setattr(
        "nadare.core.fontlibs.prefer_host_font_libs_frozen", lambda: order.append("libs")
    )
    monkeypatch.setattr(
        "nadare.core.flatpakfonts.use_app_font_cache", lambda: order.append("fontcache")
    )

    def gui() -> int:
        order.append("gui")
        return 0

    monkeypatch.setattr(entry, "_run_gui", gui)
    assert entry.main([]) == 0
    assert order[:3] == ["env", "libs", "fontcache"]
    assert order[-1] == "gui"
