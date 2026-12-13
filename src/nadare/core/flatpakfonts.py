# SPDX-License-Identifier: GPL-3.0-or-later
"""Keep the Flatpak's fontconfig away from the host user's font cache (#2457).

The Freedesktop 26.08 runtime's ``conf.d/50-flatpak.conf`` lists
``/run/host/user-fonts-cache`` (the host's ``~/.cache/fontconfig``) as a cache
directory. Other host programs write fontconfig caches there too: Chrome 154 and
later bundle fontconfig 2.18 and write ``.cache-12`` files, which the runtime's
fontconfig 2.18 also reads. A cached font with no charset then crashes Qt 6.11 in
``FcCharSetHasChar`` while it lays out the first window's text.

Before Qt loads, Nadare writes its own copy of the runtime configuration that is
the same except for that one cache directory, and points ``FONTCONFIG_FILE`` at
it. The app then builds its own cache for the user's fonts once (a few seconds,
a few MB under the app's cache folder). The host's system font cache
(``/run/host/fonts-cache``) is written by root only and stays in use.

Anything unexpected (a runtime that changed its layout, an unwritable cache
folder, a ``FONTCONFIG_FILE`` the user set) leaves the runtime's configuration
in place.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import MutableMapping
from pathlib import Path

log = logging.getLogger(__name__)

ETC_FONTS = Path("/etc/fonts")
HOST_USER_CACHE = "<cachedir>/run/host/user-fonts-cache</cachedir>"
FLATPAK_RULE = "50-flatpak.conf"
_CONF_D_INCLUDE = re.compile(r"<include(?:\s+ignore_missing=\"yes\")?\s*>conf\.d</include>")
# fontconfig only loads conf.d files whose names start with a digit and end in .conf.
_RULE_NAME = re.compile(r"^[0-9].*\.conf$")


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def build_config(etc: Path, out: Path) -> Path | None:
    """Write ``out/fonts.conf``: the runtime's config without the host user cache.

    Returns the file, or None when the runtime does not look as expected.
    """
    fonts_conf = (etc / "fonts.conf").read_text(encoding="utf-8")
    conf_d = etc / "conf.d"
    rules = sorted(p for p in conf_d.iterdir() if _RULE_NAME.match(p.name))
    flatpak_rule = conf_d / FLATPAK_RULE
    if len(_CONF_D_INCLUDE.findall(fonts_conf)) != 1 or flatpak_rule not in rules:
        log.info("Font cache: runtime fontconfig layout not recognised; left as is (#2457)")
        return None
    flatpak_text = flatpak_rule.read_text(encoding="utf-8")
    lines = flatpak_text.splitlines()
    kept = [line for line in lines if line.strip() != HOST_USER_CACHE]
    if len(kept) == len(lines):
        log.info("Font cache: runtime does not read the host user font cache (#2457)")
        return None

    out.mkdir(parents=True, exist_ok=True)
    own_rule = out / FLATPAK_RULE
    _write(own_rule, "\n".join(kept) + "\n")
    includes = "\n".join(
        f'\t<include ignore_missing="yes">{own_rule if p == flatpak_rule else p}</include>'
        for p in rules
    )
    conf = out / "fonts.conf"
    _write(conf, _CONF_D_INCLUDE.sub(lambda _m: includes.lstrip("\t"), fonts_conf))
    return conf


def use_app_font_cache(
    *,
    etc: Path = ETC_FONTS,
    env: MutableMapping[str, str] | None = None,
    in_flatpak: bool | None = None,
) -> Path | None:
    """In the Flatpak, set ``FONTCONFIG_FILE`` to the config from :func:`build_config`.

    Must run before Qt (and so fontconfig) is loaded. Never raises.
    """
    environ = os.environ if env is None else env
    try:
        if in_flatpak is None:
            from nadare.core import sandbox

            in_flatpak = sandbox.in_flatpak()
        if not in_flatpak or environ.get("FONTCONFIG_FILE"):
            return None
        cache = Path(environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        conf = build_config(etc, cache / "nadare" / "fontconfig-conf")
    except Exception:  # noqa: BLE001 - a broken font config must never stop the start
        log.warning("Font cache: could not write the app font config (#2457)", exc_info=True)
        return None
    if conf is not None:
        environ["FONTCONFIG_FILE"] = str(conf)
        log.info("Font cache: using %s without the host user font cache (#2457)", conf)
    return conf
