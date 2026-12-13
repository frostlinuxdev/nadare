#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Put the desktop entry, icon and AppStream metainfo into an AppDir.
#
# The desktop file is named after the app id, so it matches the metainfo's
# <launchable type="desktop-id">: app catalogs and software centres
# (`appstreamcli validate-tree`) link the two by that name (#2352). The window
# keeps WM_CLASS / StartupWMClass "nadare", so docks still match it.
#
# The AppImage catalog's appdir-lint.sh (#2355) only finds metainfo named
# *appdata.xml, so the AppImage ships the metainfo under that name (the Flatpak
# keeps .metainfo.xml), and wants a PNG .DirIcon: the SVG is rendered to a
# 256x256 PNG with PYTHON (PyQt6's QtSvg; default python3). The SVG stays in
# hicolor; the root holds only the PNG, so appimagetool picks it.
#
# Usage: scripts/stage_appimage_metadata.sh APPDIR   (run from the repo root)
set -euo pipefail
appdir="${1:?usage: stage_appimage_metadata.sh APPDIR}"
app_id="io.github.frostlinuxdev.Nadare"

mkdir -p "$appdir/usr/share/applications" \
    "$appdir/usr/share/icons/hicolor/scalable/apps" \
    "$appdir/usr/share/icons/hicolor/256x256/apps" \
    "$appdir/usr/share/metainfo"
cp packaging/nadare.desktop "$appdir/$app_id.desktop"
cp packaging/nadare.desktop "$appdir/usr/share/applications/$app_id.desktop"
cp packaging/nadare.svg "$appdir/usr/share/icons/hicolor/scalable/apps/nadare.svg"
"${PYTHON:-python3}" scripts/render_icon_png.py packaging/nadare.svg "$appdir/nadare.png" 256
cp "$appdir/nadare.png" "$appdir/usr/share/icons/hicolor/256x256/apps/nadare.png"
ln -sfn nadare.png "$appdir/.DirIcon"
cp "packaging/flatpak/$app_id.metainfo.xml" "$appdir/usr/share/metainfo/$app_id.appdata.xml"
