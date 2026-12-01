# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardening of the one-click sign-in after the 11-29 review: what the page may ask for,
tricky addresses, the answer pipe between Nadare and the window, and the loopback."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from _backend_helpers import make_jwt
from test_signin_window import ws_send

from nadare.core import netmarble as nm
from nadare.core import signin_helper
from nadare.signin import bridge, loopback

SRC = Path(__file__).resolve().parents[1] / "src"
STATE = "STATEstate123456"
PAGE = "https://members.netmarble.com/auth/signin"
RETURN = "ws://127.0.0.1:5000/nadare?state=" + STATE


# ---- addresses that read differently to Python and to a browser ------------------------------
TRICKY = [
    "https://evil.example\\@members.netmarble.com/x",
    "https://user:pw@members.netmarble.com/x",
    "https://evil.example@members.netmarble.com/x",
    "https://members.netmarble.com/x\n",
    "https://members.netmarble.com/x y",
]


@pytest.mark.parametrize("url", TRICKY)
def test_a_tricky_address_is_not_netmarble(url):
    assert not nm.is_netmarble_https(url)
    raw = json.dumps(["sendToHost", "openSnsLoginToLauncher", [url]])
    assert bridge.decide(raw, return_url=RETURN, page_url=PAGE).kind == "ignore"


def test_a_plain_netmarble_address_still_is():
    assert nm.is_netmarble_https("https://members.netmarble.com/google?x=1")
    assert nm.is_netmarble_https("https://netmarble.com/")
    assert not nm.is_netmarble_https("https://netmarble.com.evil.example/")
    assert not nm.is_netmarble_https("http://members.netmarble.com/")


def test_a_pasted_address_with_a_user_part_is_refused():
    token = make_jwt("P1")
    good = f"https://launcher.netmarble.com/done?state={STATE}&accessToken={token}"
    assert nm.token_from_paste(good, STATE) == token
    with pytest.raises(nm.NetmarbleError):
        nm.token_from_paste(good.replace("https://", "https://evil.example\\@"), STATE)


def test_the_window_no_longer_navigates_to_data_addresses():
    assert not bridge.allowed_scheme("data:text/html,<script>1</script>")
    assert bridge.allowed_scheme("https://members.netmarble.com/")
    assert bridge.allowed_scheme("about:blank")


# ---- only Netmarble's own page may talk to Nadare --------------------------------------------
def test_a_page_that_is_not_netmarble_cannot_hand_over_a_token():
    raw = json.dumps(["sendToHost", "callbackLauncher", [f"?accessToken={make_jwt('X')}"]])
    assert bridge.decide(raw, return_url=RETURN, page_url=PAGE).kind == "token"
    for page in ("https://evil.example/", "about:blank", "", TRICKY[0]):
        assert bridge.decide(raw, return_url=RETURN, page_url=page).kind == "ignore"


def test_a_page_that_is_not_netmarble_cannot_open_the_browser():
    raw = json.dumps(["sendToHost", "openSnsLoginToLauncher", ["https://members.netmarble.com/g"]])
    assert bridge.decide(raw, return_url=RETURN, page_url=PAGE).kind == "open_browser"
    assert bridge.decide(raw, return_url=RETURN, page_url="https://evil.example/").kind == "ignore"


def test_the_browser_result_only_goes_back_to_netmarble():
    assert bridge.may_deliver(PAGE)
    assert not bridge.may_deliver("https://evil.example/")
    assert not bridge.may_deliver("")


@pytest.mark.parametrize("window", ["webkit.py", "__main__.py"])
def test_both_windows_check_the_page_before_listening_or_answering(window):
    text = (SRC / "nadare" / "signin" / window).read_text()
    assert "page_url=" in text and "bridge.may_deliver(" in text


# ---- the answer pipe -------------------------------------------------------------------------
def _script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "fake_helper.py"
    head = "import json, os, sys, time\nreq = json.loads(sys.stdin.readline())\n"
    path.write_text(head + textwrap.dedent(body))
    return [sys.executable, str(path)]


def _run(cmd, **kw):
    return signin_helper.run(cmd, "https://members.netmarble.com/a", "S" * 16, **kw)


def test_engine_chatter_before_the_answer_is_skipped(tmp_path):
    body = (
        'print("libEGL warning: DRI2: failed to authenticate", flush=True)\n'
        'print("{not json", flush=True)\n'
        'print(json.dumps({"ok": True, "token": "TOK"}), flush=True)\n'
    )
    assert _run(_script(tmp_path, body)) == "TOK"


def test_half_a_line_does_not_outlast_the_time_limit(tmp_path):
    cmd = _script(tmp_path, 'sys.stdout.write("{\\"ok\\""); sys.stdout.flush(); time.sleep(60)\n')
    started = time.monotonic()
    with pytest.raises(signin_helper.HelperTimeout):
        _run(cmd, timeout=0.5)
    assert time.monotonic() - started < 5


def test_half_a_line_does_not_outlast_a_cancel(tmp_path):
    from nadare.core.events import Cancel, Cancelled

    cmd = _script(tmp_path, 'sys.stdout.write("{"); sys.stdout.flush(); time.sleep(60)\n')
    cancel = Cancel()
    started = time.monotonic()

    import threading

    threading.Timer(0.5, cancel.cancel).start()
    with pytest.raises(Cancelled):
        _run(cmd, cancel=cancel)
    assert time.monotonic() - started < 5


def test_endless_output_without_an_answer_is_cut_off(tmp_path):
    cmd = _script(tmp_path, 'while True: sys.stdout.write("x" * 65536); sys.stdout.flush()\n')
    with pytest.raises(signin_helper.HelperError):
        _run(cmd, timeout=10)


def test_a_window_that_dies_before_reading_is_a_helper_error(tmp_path):
    path = tmp_path / "dies.py"
    path.write_text("import os\nos._exit(3)\n")
    big = "https://members.netmarble.com/a?" + "x" * 300_000  # more than a pipe holds
    with pytest.raises(signin_helper.HelperError):
        signin_helper.run([sys.executable, str(path)], big, "S" * 16)


def test_a_timeout_reported_by_the_window_is_a_timeout(tmp_path):
    body = 'print(json.dumps({"ok": False, "reason": "timeout"}))\n'
    with pytest.raises(signin_helper.HelperTimeout):
        _run(_script(tmp_path, body))


def test_the_window_gets_to_close_itself_after_answering(tmp_path):
    flag = tmp_path / "closed-cleanly"
    body = (
        'print(json.dumps({"ok": True, "token": "TOK"}), flush=True)\n'
        "time.sleep(0.5)\n"
        f"open({str(flag)!r}, 'w').close()\n"
    )
    assert _run(_script(tmp_path, body)) == "TOK"
    assert flag.exists()


def _gone(pid: int) -> bool:
    """Dead, or a zombie: the killed grandchild is nobody's child here, and in a container
    whose PID 1 never reaps it stays a zombie that ``kill(pid, 0)`` still finds."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat.rpartition(")")[2].split()[0] == "Z"


def test_the_web_engine_processes_go_with_the_window(tmp_path):
    pidfile = tmp_path / "child.pid"
    body = (
        "import subprocess\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        'print(json.dumps({"ok": True, "token": "TOK"}), flush=True)\n'
        "time.sleep(60)\n"
    )
    assert _run(_script(tmp_path, body)) == "TOK"
    pid = int(pidfile.read_text())
    for _ in range(50):
        if _gone(pid):
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail("the window's child process outlived it")


def test_the_window_does_not_see_secrets(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("NADARE_INDEX_TOKEN", "secret")
    env = signin_helper._env()
    assert "GITHUB_TOKEN" not in env and "NADARE_INDEX_TOKEN" not in env
    assert env.get("PATH") == os.environ.get("PATH")


def test_a_packaged_nadare_does_not_hand_its_own_libraries_to_the_window(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    for name in ("GI_TYPELIB_PATH", "QML2_IMPORT_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "GTK_PATH"):
        monkeypatch.setenv(name, "/tmp/.mount_x/usr/lib")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI/lib")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/host/lib")
    env = signin_helper._env()
    for name in ("GI_TYPELIB_PATH", "QML2_IMPORT_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "GTK_PATH"):
        assert name not in env
    assert env.get("LD_LIBRARY_PATH") == "/opt/host/lib"


def test_the_probe_ignores_chatter_before_its_answer(monkeypatch):
    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, "Gtk-Message: something\nok\n", "")

    monkeypatch.setattr(signin_helper.subprocess, "run", fake_run)
    assert signin_helper._probe("/usr/bin/python3")


# ---- the windows keep stdout for the answer --------------------------------------------------
def _shipped_copy(tmp_path: Path) -> Path:
    """Only the files a packaged Nadare ships for the desktop window."""
    root = tmp_path / "signin-src"
    for rel in signin_helper.SYSTEM_WINDOW_SOURCES:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SRC / rel, dest)
    return root


def test_the_shipped_files_alone_start_the_window(tmp_path):
    root = _shipped_copy(tmp_path)
    out = subprocess.run(
        [sys.executable, "-I", "-c", signin_helper.BOOT, str(root)],
        input="nope\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert json.loads(out.stdout) == {"ok": False, "reason": "bad request"}


def test_a_broken_engine_install_is_an_answer_not_a_crash(tmp_path):
    root = _shipped_copy(tmp_path)
    gi = root / "gi"
    gi.mkdir()
    # stands in for a half-installed WebKitGTK: the typelib is there, its library is not;
    # it also prints to stdout the way some drivers and libraries do
    (gi / "__init__.py").write_text(
        "import os\nos.write(1, b'driver chatter\\n')\n"
        "def require_version(*a):\n    raise RuntimeError('Typelib file for WebKit2 broken')\n"
    )
    request = json.dumps({"url": "https://members.netmarble.com/x", "state": STATE})
    out = subprocess.run(
        [sys.executable, "-I", "-c", signin_helper.BOOT, str(root)],
        input=request + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    lines = out.stdout.splitlines()
    assert len(lines) == 1, out.stdout
    answer = json.loads(lines[0])
    assert answer["ok"] is False and answer["reason"].startswith("no web engine")


def test_a_window_keeps_its_answer_line_to_itself():
    code = textwrap.dedent(
        """
        import os, sys
        sys.path.insert(0, sys.argv[1])
        from nadare.signin import bridge
        out = bridge.private_stdout()
        os.write(1, b"chatter\\n")
        print("more chatter")
        out.write("ANSWER\\n"); out.flush()
        """
    )
    got = subprocess.run(
        [sys.executable, "-I", "-c", code, str(SRC)], capture_output=True, text=True, timeout=30
    )
    assert got.stdout == "ANSWER\n"


# ---- the loopback ----------------------------------------------------------------------------
def test_the_loopback_needs_a_real_state():
    with pytest.raises(nm.NetmarbleError):
        loopback.Loopback("", lambda m: None)


def test_the_loopback_refuses_a_second_blank_state():
    got: list[str] = []
    server = loopback.Loopback(STATE, got.append)
    try:
        head = ws_send(server.port, f"/nadare?state={STATE}&state=", "x")
        assert head.startswith(b"HTTP/1.1 403") and got == []
    finally:
        server.close()


def test_an_idle_connection_does_not_hold_up_the_real_one():
    got: list[str] = []
    server = loopback.Loopback(STATE, got.append)
    idle = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    try:
        started = time.monotonic()
        assert ws_send(server.port, f"/nadare?state={STATE}", "msg").startswith(b"HTTP/1.1 101")
        assert server.wait(5) and got == ["msg"]
        assert time.monotonic() - started < 5
    finally:
        idle.close()
        server.close()
