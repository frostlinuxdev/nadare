#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Remove libraries from the AppImage bundle that every host has and that a copy would shadow (#2355).
#
# They are on AppImage/AppImages' excludelist, so the AppImage catalog's appdir-lint.sh warns on
# each. The C++ runtime is the harmful one: the build box's (Ubuntu 22.04) older copy shadows the
# host's, and the host's Mesa then fails to load (packaging/signin.spec drops it for the same
# reason). The rest are base libraries on every desktop system, ABI-stable; harfbuzz must match
# the host's freetype, which the entry point loads first (#669).
#
# Kept on purpose: the GLVND loader stack (build_appimage.sh: minimal distros ship none) and
# fontconfig/freetype in fallback-libs/ (#669).
#
# Usage: scripts/drop_host_libs.sh INTERNAL   (the bundle's _internal folder)
set -euo pipefail
internal="${1:?usage: drop_host_libs.sh INTERNAL}"
host_only_libs=(
    libstdc++.so.6 libgcc_s.so.1
    libz.so.1 libexpat.so.1 libuuid.so.1 libcom_err.so.2 libgpg-error.so.0
    libX11.so.6 libX11-xcb.so.1
    libharfbuzz.so.0 libfribidi.so.0
)
for lib in "${host_only_libs[@]}"; do
    find "$internal" -name "$lib" \( -type f -o -type l \) -print0 | while IFS= read -r -d '' path; do
        rm -f "$path"
        echo "    - ${path#"$internal"/} (the host's copy is used)"
    done
done
