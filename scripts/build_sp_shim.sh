#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Build the Silver Palace launch helper from source (mingw-w64).
#
#   scripts/build_sp_shim.sh [out.exe]   # default: src/nadare/assets/sp_handoff.exe
#
# The helper is key-free: it only creates the named mapping it is given, sets
# HESDK_LAUNCHER_DIR, and starts the game. Put the SHA-256 it prints into
# SHIM_PREBUILT_SHA256 in src/nadare/core/silverpalace_direct.py.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
out=${1:-$root/src/nadare/assets/sp_handoff.exe}
src=$root/src/nadare/core/shim_src/sp_handoff.c
command -v x86_64-w64-mingw32-gcc >/dev/null || {
    echo "x86_64-w64-mingw32-gcc not found (install mingw-w64)" >&2
    exit 1
}
# -mwindows: no console window opens on the desktop when it runs.
x86_64-w64-mingw32-gcc -O2 -Wall -Wextra -mwindows -o "$out" "$src"
sha256sum "$out"
