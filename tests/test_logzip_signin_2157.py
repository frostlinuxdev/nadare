# SPDX-License-Identifier: GPL-3.0-or-later
"""The log zip never carries sign-in or account data (#2157).

Every value here is made up for the test. Games and their SDKs print sign-in data in shapes the
earlier masks did not know: values with no key (phones), signed CDN URLs, keys not on the list,
escaped JSON inside a log line, and bare session blobs.
"""

from __future__ import annotations

import json
import os
import time
import zipfile
from pathlib import Path

import pytest

from nadare.core import events, gamelogs, logview


def game(text: str) -> str:
    """What a game's own log line becomes in the zip."""
    return gamelogs.mask(logview.redacted(text))


def own(text: str) -> str:
    """What a line of Nadare's own log becomes in the zip."""
    return logview.redacted(text)


# ---- values with no key --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line, secret",
    [
        ("contact tester.one@example.org now", "tester.one@example.org"),
        ("bound phone +81 90-1234-5678 ok", "1234-5678"),
        ("sms to +1 (555) 010-9999 sent", "010-9999"),
        ("verify +44 7700 900123 done", "7700 900123"),
        ("+8613800138000 linked", "13800138000"),
        ("Cookie: sid=Abc123; other=Zyx987", "Zyx987"),
        ("Set-Cookie: SESS=deadbeefcafe; Path=/", "deadbeefcafe"),
        ("Authorization: Bearer abc.def-ghi_jkl", "abc.def-ghi_jkl"),
    ],
)
def test_values_with_no_key_are_hidden(line, secret):
    assert secret not in game(line)
    assert secret not in own(line)


# ---- secrets in URL query strings ----------------------------------------------------------------


@pytest.mark.parametrize(
    "param", ["token", "access_token", "code", "ticket", "sign", "auth", "session"]
)
def test_query_secrets_are_hidden_but_the_url_stays_readable(param):
    line = f"GET https://api.example.net/v1/login?{param}=Qv7secretvalue&lang=en"
    for out in (game(line), own(line)):
        assert "Qv7secretvalue" not in out
        assert "https://api.example.net/v1/login?" in out


def test_a_signed_cdn_url_hides_its_signature_policy_and_key_id():
    line = (
        "download https://cdn.example.net/res/pack01.bin?Expires=1799999999"
        "&Signature=Sg1~abcDEF&Key-Pair-Id=KP7Z12345&Policy=eyJTdGF0ZW1lbnQi"
    )
    out = game(line)
    for secret in ("Sg1~abcDEF", "KP7Z12345", "eyJTdGF0ZW1lbnQi"):
        assert secret not in out, secret
    assert "https://cdn.example.net/res/pack01.bin?Expires=1799999999" in out


# ---- key names that were not on the list ---------------------------------------------------------


@pytest.mark.parametrize(
    "line, secret",
    [
        ("cuid: 99887766", "99887766"),
        ("last_login_cuid=55443322", "55443322"),
        ('{"sdkToken":"sdkval1"}', "sdkval1"),
        ("loginToken=lt99", "lt99"),
        ("authKey: ak77", "ak77"),
        ("sessionKey=sk66", "sk66"),
        ("ticket: tk55", "tk55"),
        ("mail: someone", "someone"),
        ('{"mail":"someone2"}', "someone2"),
        ('payload {\\"token\\":\\"nestedval\\"}', "nestedval"),
        ('payload {\\"sdkToken\\":\\"nest2\\",\\"cuid\\":\\"777123\\"}', "nest2"),
        ('payload {\\"sdkToken\\":\\"nest2\\",\\"cuid\\":\\"777123\\"}', "777123"),
    ],
)
def test_new_key_names_and_escaped_json_are_hidden(line, secret):
    assert secret not in game(line)


@pytest.mark.parametrize(
    "line, secret",
    [
        # Field names seen in real SDK logs on the test machines (12-04), with made-up values:
        # a numbered uid field, the sign-in name, and two account-id names.
        ('{"LOGIN_UID":"","LOGIN_UID_2":"81234567"}', "81234567"),
        ('{"LOGIN_NAME":"made.up.name"}', "made.up.name"),
        ("login_name=madeupname", "madeupname"),
        ("account_name: madeup2", "madeup2"),
        ("login ok, aid: 81234567", "81234567"),
        ('{"account_id":1,"combo_id":"81234569"}', "81234569"),
        ('{"account_mid":"abcde_12345"}', "abcde_12345"),
    ],
)
def test_sdk_sign_in_fields_from_real_logs_are_hidden(line, secret):
    assert secret not in game(line)


@pytest.mark.parametrize(
    "line",
    [
        # Words that end like the new keys keep their values.
        "paid: 3 items",
        "pyramid=4 levels",
        "said: hello",
    ],
)
def test_words_ending_like_the_new_keys_are_kept(line):
    assert game(line).split()[1:] == line.split()[1:]


# ---- long blobs ----------------------------------------------------------------------------------

HEX_SESSION = "0123456789abcdef0123456789abcdef"  # 32 hex: a 128-bit session id
B64_SESSION = "dGhpcyBpcyBhIGZha2Ugc2Vzc2lvbiBibG9i=="


@pytest.mark.parametrize(
    "line, secret",
    [
        (f"session restored {HEX_SESSION}", HEX_SESSION),
        (f"resume with {B64_SESSION} ok", B64_SESSION[:-2]),
        ("state Zk3Qx9Lm2Vb8Nc4Rt7Wy1Pa6Sd5Fg0HjKe", "Zk3Qx9Lm2Vb8Nc4Rt7Wy1Pa6Sd5Fg0HjKe"),
    ],
)
def test_session_blobs_in_game_logs_are_hidden_whole(line, secret):
    out = game(line)
    assert secret not in out
    assert secret[:8] not in out and secret[-8:].rstrip("=") not in out  # no part survives


@pytest.mark.parametrize(
    "line",
    [
        # Hashes a game names as such, Wine crash addresses, readable identifiers and paths.
        "asset bundle hash: 9f86d081884c7d659a2feaa0c55ad015",
        "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08 data.pak",
        "Unhandled page fault on read access to 000000000000036E at address 00006FFFFFC174D7",
        "Loaded AssetBundleLoaderProviderManager in UnityEngine.CoreModule",
        "Assets/Scripts/Gameplay/Characters/PlayerController2D.prefab loaded",
        "[2026-12-03 10:11:12.345] exit code=1 after 4.2s",
        "GPU: AMD Radeon RX 6700 XT (device 0x73df) vulkan 1.3.296",
    ],
)
def test_harmless_game_lines_are_kept_verbatim(line):
    assert game(line) == line


@pytest.mark.parametrize(
    "line",
    [
        "Nadare 0.9.1 (git 3f2c1a9b7e5d4c3b2a1f0e9d8c7b6a5f4e3d2c1b)",
        "checksum ok sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "Unhandled exception: page fault on read access to 0x000000000000036e in 64-bit code "
        "(0x00006fffffc174d7).",
        "+0.512s step: launching the game",
    ],
)
def test_nadare_own_lines_keep_hashes_and_addresses(line):
    assert own(line) == line


# ---- a mask hides the whole value ----------------------------------------------------------------


@pytest.mark.parametrize(
    "line, parts",
    [
        ('token="abc def ghi"', ("abc", "def", "ghi")),
        ("authKey: ak-77/xx+yy", ("ak-77", "xx+yy")),
        ("phone +33 6 12 34 56 78", ("12 34", "56 78")),
        ("Cookie: a=one; b=two; c=three", ("one", "two", "three")),
        ("mail=first.last@example.org", ("first.last", "example.org")),
    ],
)
def test_a_mask_hides_the_whole_value(line, parts):
    out = game(line)
    for part in parts:
        assert part not in out, (part, out)


# ---- Nadare's own launch log: login arguments ----------------------------------------------------


@pytest.mark.parametrize(
    "line, secret",
    [
        ("exec: umu-run Game.exe -token=tok123", "tok123"),
        ("exec: umu-run Game.exe --login-key lk456", "lk456"),
        ("exec: umu-run Game.exe -loginKey=lk789", "lk789"),
        ("exec: umu-run Game.exe --auth-key ak321 -windowed", "ak321"),
        ("env: GAME_ARGS=-sessionKey=sk999", "sk999"),
    ],
)
def test_login_arguments_in_launch_lines_are_masked(line, secret):
    assert secret not in own(line)
    assert secret not in events.mask(line)  # also when the launch log is written


def test_launch_line_keeps_its_ordinary_arguments():
    line = "exec: umu-run Game.exe --login-key lk456 -windowed -screen-width 1920"
    out = own(line)
    assert "-windowed -screen-width 1920" in out and "umu-run Game.exe --login-key" in out


# ---- file names inside the zip -------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, secret",
    [
        ("prefix/AppData/LocalLow/Studio/Game/uid_918273645/output_log.txt", "918273645"),
        ("prefix/AppData/LocalLow/Studio/Game/account-55667788.log", "55667788"),
        ("prefix/AppData/LocalLow/Studio/Game/tester.one@example.org/Player.log", "tester.one"),
    ],
)
def test_account_ids_in_game_log_names_are_hidden(name, secret):
    assert secret not in gamelogs.mask_name(logview.redacted(name))


def test_dated_game_log_names_are_kept():
    name = "prefix/AppData/LocalLow/kurogame/PGR/log/2026_11_26_07_09_32.log"
    assert gamelogs.mask_name(name) == name


# ---- the redact-off option says what stays in ----------------------------------------------------


def test_the_redact_off_text_mentions_sign_in_data(tmp_path):
    from nadare.core import i18n

    dest = tmp_path / "out.zip"
    (tmp_path / "logs").mkdir()
    logview.bundle([], tmp_path / "logs", dest, redact=False)
    with zipfile.ZipFile(dest) as zf:
        readme = zf.read("README.txt").decode()
    assert "sign-in" in readme
    catalogue = Path(i18n.__file__).parent.parent / "assets" / "locales" / "en.json"
    assert logview.REDACT_OFF_HINT in json.loads(catalogue.read_text(encoding="utf-8"))
    assert "sign-in" in i18n.translate(logview.REDACT_OFF_HINT, "en")
    assert "sign-in" in i18n.translate(logview.REDACT_OFF_HINT, "xx")  # falls back to English


def test_the_logs_dialog_redact_box_explains_it(qtbot, tmp_path):
    from nadare.gui.logs_dialog import LogsDialog

    dialog = LogsDialog([], directory=tmp_path, follow=False)
    qtbot.addWidget(dialog)
    assert "sign-in" in dialog.redact_box.toolTip()


# ---- end to end ----------------------------------------------------------------------------------

PLANTED_SECRETS = {
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLXRlc3QtdmFsdWU",
    "bearer": "Bt0kenValue.abc-123",
    "token": "tokenvalue42xyz",
    "email": "planted.person@example.com",
    "phone": "+49 151 2345 6789",
    "cookie": "ck_value_31337",
    "cuid": "424242424",
    "session": HEX_SESSION,
}
HARMLESS = [
    "[Info] Initialising graphics device: Vulkan 1.3",
    "Loaded AssetBundleLoaderProviderManager in UnityEngine.CoreModule",
    "asset bundle hash: 9f86d081884c7d659a2feaa0c55ad015",
    "err:module:import_dll Library steam_api64.dll not found",
    "Unhandled page fault on read access to 000000000000036E at address 00006FFFFFC174D7",
]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    now = time.time()
    os.utime(path, (now, now))


def test_zip_from_synthetic_logs_holds_no_planted_secret(tmp_path):
    s = PLANTED_SECRETS
    secret_lines = [
        f"[SDK] login ok token={s['token']} jwt {s['jwt']}",
        f"[HTTP] Authorization: Bearer {s['bearer']}",
        f"[HTTP] Cookie: sid={s['cookie']}; lang=en",
        f"[Account] bound {s['email']} phone {s['phone']}",
        f'[SDK] payload {{\\"cuid\\":\\"{s["cuid"]}\\"}}',
        f"[Net] session resumed {s['session']}",
    ]
    text = "\n".join([*HARMLESS, *secret_lines]) + "\n"
    logs = tmp_path / "logs"
    _write(logs / "g" / "launch-20261203-101010.log", text)
    install = tmp_path / "Game" / "install"
    prefix = tmp_path / "Game" / "prefix"
    install.mkdir(parents=True)
    _write(
        prefix
        / "drive_c"
        / "users"
        / "steamuser"
        / "AppData"
        / "LocalLow"
        / "Studio"
        / "G"
        / f"uid_{s['cuid']}"
        / "Player.log",
        text,
    )

    dest = tmp_path / "out.zip"
    count = logview.bundle(["g"], logs, dest, profile="g", game_folders={"g": (install, prefix)})
    assert count == 2
    with zipfile.ZipFile(dest) as zf:
        entries = {name: zf.read(name).decode() for name in zf.namelist()}
    game_entries = [name for name in entries if "/game/" in name]
    assert len(game_entries) == 1
    blob = "\n".join([*entries, *entries.values()])
    for shape, secret in s.items():
        if shape in ("session", "cuid"):
            continue  # account keys and bare blobs are hidden in game logs only; checked below
        assert secret not in blob, shape
    assert "2345 6789" not in blob
    assert s["session"] not in entries[game_entries[0]]
    assert s["cuid"] not in entries[game_entries[0]] and s["cuid"] not in game_entries[0]
    for line in HARMLESS:
        assert line in entries[game_entries[0]], line
