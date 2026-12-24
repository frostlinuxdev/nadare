#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
#
# Build the one-click sign-in window (nadare.signin) as its own download:
#   scripts/build_signin_helper.sh [OUT_DIR]
# Writes OUT_DIR/nadare-signin-<version>-x86_64.tar.gz, laid out as nadare-signin/nadare-signin
# (what nadare.core.signin_helper.install expects), and prints the Pin to put in signin_helper.PIN.
# The environment is exactly uv.lock (extras build + signin), like the AppImage build.
set -euo pipefail
cd "$(dirname "$0")/.."
root="$(pwd -P)"
out="${1:-$root/dist}"
# The pin may span several lines: the first version= from "PIN = Pin(" on.
version="$(sed -n '/^PIN = Pin(/,/^)/s/.*version="\([^"]*\)".*/\1/p' src/nadare/core/signin_helper.py)"
[ -n "$version" ] || { echo "could not read the helper version from signin_helper.PIN" >&2; exit 2; }
venv="${NADARE_SIGNIN_VENV:-${XDG_CACHE_HOME:-$HOME/.cache}/nadare-signin-build/venv}"
work="${NADARE_SIGNIN_WORK:-${XDG_CACHE_HOME:-$HOME/.cache}/nadare-signin-build/work}"
mkdir -p "$out" "$work"

UV_PROJECT_ENVIRONMENT="$venv" uv sync -q --locked --extra build --extra signin
py="$venv/bin/python"
"$py" -c "import PyQt6.QtWebEngineWidgets, PyInstaller"

rm -rf "$work/dist" "$work/build"
"$py" -m PyInstaller --clean -y --distpath "$work/dist" --workpath "$work/build" \
  packaging/signin.spec
app="$work/dist/nadare-signin"
[ -x "$app/nadare-signin" ] || { echo "the build has no nadare-signin program" >&2; exit 3; }
# The C++ runtime must come from the system (packaging/signin.spec says why).
if find "$app" -name 'libstdc++.so*' -o -name 'libgcc_s.so*' | grep -q .; then
  echo "the build bundles the C++ runtime (libstdc++/libgcc_s); it must not" >&2
  exit 3
fi

# Licences: Nadare's own, and those of the Qt and Chromium code inside the web engine.
mkdir -p "$app/licences"
cp LICENSE "$app/licences/NADARE-LICENSE"
"$py" - "$app/licences" <<'PY'
import importlib.metadata as m, pathlib, shutil, sys
dest = pathlib.Path(sys.argv[1])
for name in ("PyQt6", "PyQt6-Qt6", "PyQt6-sip", "PyQt6-WebEngine", "PyQt6-WebEngine-Qt6"):
    dist = m.distribution(name)
    for f in dist.files or []:
        low = f.name.lower()
        if "licen" in low or "copying" in low or "notice" in low or "chromium" in low:
            src = pathlib.Path(dist.locate_file(f))
            if src.is_file():
                shutil.copy(src, dest / f"{name}-{f.name}")
PY

# A reproducible archive: sorted names, fixed times and owners, no gzip timestamp.
epoch="${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || echo 0)}"
archive="$out/nadare-signin-$version-x86_64.tar.gz"
tar --sort=name --mtime="@$epoch" --owner=0 --group=0 --numeric-owner \
  -C "$work/dist" -cf - nadare-signin | gzip -n -9 > "$archive"
sha="$(sha256sum "$archive" | cut -d' ' -f1)"
size="$(stat -c %s "$archive")"
unpacked="$(du -sb "$app" | cut -f1)"
echo "ARCHIVE=$archive"
echo "SHA256=$sha SIZE=$size UNPACKED=$unpacked"
echo "PIN = Pin(version=\"$version\", url=\"<release asset URL>\", sha256=\"$sha\", size=$size)"
