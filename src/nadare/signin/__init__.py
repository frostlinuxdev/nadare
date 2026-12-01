# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""One-click sign-in window, shipped as its own small program.

Today it serves Netmarble (Mongil: Star Dive).

The sign-in page is shown in a window of its own, the way Netmarble's launcher shows it, so
the user never copies an address. It needs a web engine. Where the desktop has WebKitGTK,
:mod:`.webkit` uses it on the system's Python, with no download. Elsewhere (SteamOS, the
Flatpak) :mod:`.__main__` runs on Qt WebEngine, a separate download that is not part of Nadare.
Only those two modules import a web engine.

The program reads ``{"url": ..., "state": ...}`` as one JSON line on stdin and writes one JSON
line on stdout: ``{"ok": true, "token": ...}``, or ``{"ok": false, "reason": ...}``.
"""
