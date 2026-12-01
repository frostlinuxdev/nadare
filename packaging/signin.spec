# -*- mode: python ; coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
#
# PyInstaller recipe for the one-click sign-in window, a separate download
# (nadare.core.signin_helper). Build it with scripts/build_signin_helper.sh, not by hand.
#
# Output: dist/nadare-signin/ (onedir) with the `nadare-signin` program. Only the helper's
# own modules are analysed: it must not pull in the rest of Nadare.

import os

ROOT = os.path.abspath(os.path.join(SPECPATH, os.pardir))
SRC = os.path.join(ROOT, "src")

a = Analysis(
    [os.path.join(SPECPATH, "signin_entry.py")],
    pathex=[SRC],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Nothing of the launcher itself; Qt modules the window never uses.
    excludes=[
        "nadare.gui",
        "nadare.backends",
        "nadare.app",
        "PyQt6.QtQml",
        "PyQt6.QtQuick",
        "PyQt6.QtMultimedia",
        "PyQt6.QtSql",
        "PyQt6.QtTest",
        "PyQt6.QtPdf",
        "PyQt6.QtPdfWidgets",
        "tkinter",
    ],
    noarchive=False,
)
# Trim what a sign-in window never uses (about a quarter of the size). Anything dropped
# that a system still needed would load from the system, as unbundled libraries do.
# * GTK's theme plugin and the libraries only it needs: Qt draws its own widgets.
# * Qt's translations, and every Chromium locale but en-US (its fallback; the page's own
#   language comes from the sign-in address).
# * Qt PDF (the web engine's PDF viewer) and the developer tools' resources.
# * The C++ runtime: every system has one at least as new as the build box's (22.04), and a
#   bundled older copy shadows it, so the system's graphics drivers (Mesa needs a newer
#   libstdc++) fail to load, EGL does not start and the window aborts (KDE rig, 2026-11-30).
_GTK_ONLY = (
    "libqgtk3.so", "libgtk-3.so", "libgdk-3.so", "libatk-1.0.so", "libatk-bridge-2.0.so",
    "libatspi.so", "libcairo-gobject.so", "libgdk_pixbuf-2.0.so", "libpangocairo-1.0.so",
    "libepoxy.so", "libcloudproviders.so", "libavahi-client.so", "libavahi-common.so",
)
_SYSTEM_ONLY = ("libstdc++.so", "libgcc_s.so")
_KEEP_LOCALE = "qtwebengine_locales/en-US.pak"


def _wanted(entry):
    dest = entry[0].replace(os.sep, "/")
    name = dest.rsplit("/", 1)[-1]
    if any(name.startswith(prefix) for prefix in _GTK_ONLY + _SYSTEM_ONLY):
        return False
    if "/Qt6/translations/" in dest and not dest.endswith(_KEEP_LOCALE):
        return False
    if "Qt6Pdf" in name or name.startswith("QtPdf") or "devtools_resources" in name:
        return False
    return True


a.binaries = [entry for entry in a.binaries if _wanted(entry)]
a.datas = [entry for entry in a.datas if _wanted(entry)]

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="nadare-signin",
    debug=False,
    bootloader_ignore_signals=False,
    strip=True,
    upx=False,
    console=True,
)
# strip: the bundled Python and libraries carry debug symbols (tens of MB) nobody uses here.
coll = COLLECT(exe, a.binaries, a.datas, strip=True, upx=False, name="nadare-signin")
