# SPDX-License-Identifier: GPL-3.0-or-later
"""Check one release launch observation on stdin. No game or package access required.

Give expectations on the command line. The harness supplies a JSON object with observed
package, build, sandbox (boolean), runner, runtime, route (umu/direct/wine/native),
verb and umu_id (at the Proton child, both null without Proton), main_exe, rendered,
alive_seconds (continuous main-process lifetime before Stop), stop ("clean" on success),
remaining (number of processes left), complete (capture succeeded) and log (masked text).
Exit 0 on success, 1 on failed or incomplete evidence, 2 for invalid command-line options.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys

MAX_INPUT = 4 << 20
FAILURE = re.compile(
    r"Traceback \(most recent call last\)"
    r"|(?:proton(?:fixes)?|pressure-vessel|steam[ -]runtime).{0,96}\b(?:error\b|fatal|failed|E:)"
    r"|(?:failed to connect to|cannot connect to|unable to autolaunch).{0,40}(?:bus|dbus)",
    re.IGNORECASE,
)


def expectations(args: argparse.Namespace) -> dict:
    direct = args.package == "flatpak" and (args.sandbox == "on" or args.mode == "fallback")
    proton = args.mode in ("proton", "fallback")
    route = ("direct" if direct else "umu") if proton else args.mode
    game_id = "umu-default" if args.game_id == "none" else args.game_id
    return {
        "package": args.package,
        "build": args.build,
        "sandbox": args.sandbox == "on",
        "runner": args.runner,
        "runtime": args.runtime,
        "route": route,
        "verb": "waitforexitandrun" if proton else None,
        "umu_id": game_id if proton else None,
        "main_exe": args.exe,
        "rendered": True,
        "complete": True,
        "stop": "clean",
        "remaining": 0,
    }


def check(expected: dict, observed: object) -> list[str]:
    """Only return fixed field names. Never echo process details or log contents."""
    if not isinstance(observed, dict):
        return ["input"]
    errors = []
    for key, want in expected.items():
        # Missing evidence is different from a reported absence. JSON false also equals 0.
        if key not in observed or type(observed[key]) is not type(want) or observed[key] != want:
            errors.append(key)
    seconds = observed.get("alive_seconds")
    if (
        type(seconds) not in (float, int)
        or seconds < 30
        or (isinstance(seconds, float) and not math.isfinite(seconds))
    ):
        errors.append("alive_seconds")
    log = observed.get("log")
    if not isinstance(log, str) or not log.strip() or FAILURE.search(log):
        errors.append("log")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", choices=("flatpak", "appimage"), required=True)
    parser.add_argument("--sandbox", choices=("on", "off"), required=True)
    parser.add_argument("--mode", choices=("proton", "fallback", "wine", "native"), required=True)
    parser.add_argument("--game-id", required=True, help="none, 0 or the title's exact UMU_ID")
    for key in ("build", "runner", "runtime", "exe"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    if any(not value.strip() for value in vars(args).values()):
        parser.error("empty expectation")
    if args.mode == "fallback" and (args.package != "flatpak" or args.sandbox != "off"):
        parser.error("fallback requires Flatpak with Sandbox off")
    if args.mode in ("wine", "native") and args.game_id != "none":
        parser.error("Wine and native runs require --game-id none")
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    try:
        record = json.loads(raw) if len(raw) <= MAX_INPUT else None
    except (ValueError, RecursionError):
        record = None
    errors = check(expectations(args), record)
    print(json.dumps({"ok": not errors, "errors": errors}))
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
