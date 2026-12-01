# SPDX-License-Identifier: GPL-3.0-or-later
"""The sign-in window built on the desktop's own web engine (WebKitGTK), so most desktops
need no download. The downloaded window stays for systems without it (SteamOS, Flatpak)."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from nadare.core import signin_helper
from nadare.signin import bridge

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PUBLISHED = signin_helper.Pin("1", "https://github.com/x/y/releases/download/a/b", "ab" * 32, 1)
FAKE_PYTHON = "/usr/bin/python3"


@pytest.fixture(autouse=True)
def data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(signin_helper, "_module_available", lambda: False)
    monkeypatch.setattr(signin_helper.sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(signin_helper, "_system_python", lambda: FAKE_PYTHON)
    signin_helper.system_window.cache_clear()
    yield
    signin_helper.system_window.cache_clear()


def _webkit(monkeypatch, works: bool) -> list[list[str]]:
    calls: list[list[str]] = []

    def probe(python: str) -> bool:
        calls.append([python])
        return works

    monkeypatch.setattr(signin_helper, "_probe", probe)
    return calls


def test_a_desktop_with_webkit_gets_the_window_without_a_download(monkeypatch):
    _webkit(monkeypatch, True)
    cmd = signin_helper.command(PUBLISHED)
    assert cmd is not None
    assert cmd[:4] == [FAKE_PYTHON, "-I", "-c", signin_helper.BOOT]
    assert (Path(cmd[4]) / "nadare" / "signin" / "webkit.py").is_file()
    assert not signin_helper.offer_needed({}, PUBLISHED)  # nothing to ask about


def test_the_desktop_window_wins_over_a_downloaded_copy(monkeypatch):
    _webkit(monkeypatch, True)
    monkeypatch.setattr(signin_helper, "is_installed", lambda pin=None: True)
    assert signin_helper.command(PUBLISHED)[0] == FAKE_PYTHON


def test_without_webkit_the_download_is_still_offered(monkeypatch):
    _webkit(monkeypatch, False)
    assert signin_helper.command(PUBLISHED) is None
    assert signin_helper.offer_needed({}, PUBLISHED)


def test_a_flatpak_never_looks_for_the_desktop_engine(monkeypatch):
    calls = _webkit(monkeypatch, True)
    monkeypatch.setattr(signin_helper.sandbox, "in_flatpak", lambda: True)
    assert signin_helper.system_window() is None
    assert calls == []


def test_without_a_system_python_there_is_no_desktop_window(monkeypatch):
    calls = _webkit(monkeypatch, True)
    monkeypatch.setattr(signin_helper, "_system_python", lambda: None)
    assert signin_helper.system_window() is None
    assert calls == []


def test_the_engine_is_looked_for_once(monkeypatch):
    calls = _webkit(monkeypatch, True)
    signin_helper.command(PUBLISHED)
    signin_helper.command(PUBLISHED)
    signin_helper.offer_needed({}, PUBLISHED)
    assert len(calls) == 1


def test_the_probe_runs_isolated_with_a_time_limit(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    monkeypatch.setattr(signin_helper.subprocess, "run", fake_run)
    assert signin_helper._probe(FAKE_PYTHON)
    assert seen["cmd"][:3] == [FAKE_PYTHON, "-I", "-c"]
    assert "WebKit2', '4.1'" in seen["cmd"][3]
    assert 0 < seen["timeout"] <= 15


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess([], 1, "", "ValueError: Namespace WebKit2 not available"),
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.TimeoutExpired("python3", 10),
        OSError("no such file"),
    ],
)
def test_a_probe_that_fails_means_no_engine(monkeypatch, outcome):
    def fake_run(cmd, **kw):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(signin_helper.subprocess, "run", fake_run)
    assert not signin_helper._probe(FAKE_PYTHON)


# ---- what the system Python runs --------------------------------------------------------------
def _module_level(tree: ast.Module):
    """Statements that run on import: the module body, and inside top-level ``if``/``try``.
    Imports inside functions only run when called (``netmarble.fetch_user_name`` pulls in
    ``download``, which the window never calls)."""
    todo = list(tree.body)
    while todo:
        node = todo.pop()
        yield node
        if isinstance(node, (ast.If, ast.Try)):
            todo.extend(node.body + node.orelse)
            todo.extend(getattr(node, "finalbody", []))
            for handler in getattr(node, "handlers", []):
                todo.extend(handler.body)


def _as_file(parts: list[str]) -> str | None:
    as_mod = SRC.joinpath(*parts).with_suffix(".py")
    as_pkg = SRC.joinpath(*parts, "__init__.py")
    for hit in (as_mod, as_pkg):
        if parts and hit.is_file():
            return str(hit.relative_to(SRC))
    return None


def _nadare_imports(rel: str) -> set[str]:
    """Nadare modules (as paths under src/) that ``rel`` imports on import, directly."""
    path = SRC / rel
    tree = ast.parse(path.read_text())
    package = path.parent.relative_to(SRC).parts
    found = set()
    for node in _module_level(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                base = list(package[: len(package) - node.level + 1])
            elif node.module and node.module.split(".")[0] == "nadare":
                base = []
            else:
                continue
            mod = base + (node.module.split(".") if node.module else [])
            if (hit := _as_file(mod)) is not None:
                found.add(hit)
            for alias in node.names:  # ``from pkg import mod`` brings in pkg/mod.py too
                if (hit := _as_file(mod + [alias.name])) is not None:
                    found.add(hit)
        elif isinstance(node, ast.Import):
            assert all(a.name.split(".")[0] != "nadare" for a in node.names), rel
    return found


def test_the_import_walk_sees_a_module_imported_from_its_package():
    assert "nadare/core/netmarble.py" in _nadare_imports("nadare/signin/bridge.py")
    assert "nadare/signin/loopback.py" in _nadare_imports("nadare/signin/webkit.py")


def test_the_shipped_sources_cover_everything_the_window_imports():
    todo, seen = ["nadare/signin/webkit.py"], set()
    while todo:
        rel = todo.pop()
        if rel in seen:
            continue
        seen.add(rel)
        todo.extend(_nadare_imports(rel))
    # each package on the way needs its __init__ too
    for rel in list(seen):
        parts = Path(rel).parts
        for i in range(1, len(parts)):
            seen.add(str(Path(*parts[:i], "__init__.py")))
    assert seen <= set(signin_helper.SYSTEM_WINDOW_SOURCES)
    assert all((SRC / rel).is_file() for rel in signin_helper.SYSTEM_WINDOW_SOURCES)


def test_the_window_needs_no_qt_and_nothing_outside_the_standard_library():
    allowed = set(sys.stdlib_module_names) | {"gi", "nadare"}
    for rel in signin_helper.SYSTEM_WINDOW_SOURCES:
        tree = ast.parse((SRC / rel).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                tops = {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                tops = {node.module.split(".")[0]}
            else:
                continue
            assert tops <= allowed, (rel, tops)


def test_the_packaged_nadare_ships_those_sources():
    tree = ast.parse((ROOT / "packaging" / "nadare.spec").read_text())
    listed = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SIGNIN_WINDOW_SOURCES" for t in node.targets
        ):
            listed = ast.literal_eval(node.value)
    assert listed is not None, "nadare.spec lists the system window's sources"
    assert tuple(listed) == signin_helper.SYSTEM_WINDOW_SOURCES
    spec = (ROOT / "packaging" / "nadare.spec").read_text()
    assert repr(signin_helper.SOURCE_DIR) in spec or f'"{signin_helper.SOURCE_DIR}' in spec


def test_a_packaged_nadare_finds_its_shipped_sources(monkeypatch, tmp_path):
    for rel in signin_helper.SYSTEM_WINDOW_SOURCES:
        dest = tmp_path / signin_helper.SOURCE_DIR / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text((SRC / rel).read_text())
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert signin_helper._source_root() == tmp_path / signin_helper.SOURCE_DIR
    (tmp_path / signin_helper.SOURCE_DIR / "nadare" / "signin" / "webkit.py").unlink()
    assert signin_helper._source_root() is None


def _boot(request: str) -> dict:
    """Start the window the way Nadare does, with this interpreter standing in for the
    system one; it answers bad requests before it needs a web engine."""
    out = subprocess.run(
        [sys.executable, "-I", "-c", signin_helper.BOOT, str(SRC)],
        input=request + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    lines = out.stdout.splitlines()
    assert len(lines) == 1, (out.stdout, out.stderr)
    return json.loads(lines[0])


def test_the_boot_line_runs_the_window_and_it_refuses_a_bad_request():
    assert _boot("not json") == {"ok": False, "reason": "bad request"}


def test_the_window_only_opens_netmarble_sign_in_pages():
    answer = _boot(json.dumps({"url": "https://example.com/", "state": "abcdefgh12"}))
    assert answer == {"ok": False, "reason": "not a Netmarble sign-in address"}
    answer = _boot(json.dumps({"url": "https://members.netmarble.com/x", "state": "bad state"}))
    assert answer == {"ok": False, "reason": "invalid sign-in state"}


# ---- one page script for both engines --------------------------------------------------------
def test_both_engines_give_the_page_the_same_launcher_stand_in():
    qt = bridge.shim(bridge.QT_CONNECT)
    webkit = bridge.shim(bridge.WEBKIT_CONNECT)
    for script in (qt, webkit):
        assert "window.ipcRenderer" in script
        assert "window.__nadareDeliver" in script
    assert "qt.webChannelTransport" in qt and "messageHandlers" not in qt
    assert "window.webkit.messageHandlers.nadare.postMessage" in webkit
    assert "QWebChannel" not in webkit


# ---- the browser's "allow this site to reach this device" prompt -----------------------------
def test_the_hint_tells_the_player_to_allow_the_browser_prompt():
    hint = bridge.BROWSER_HINT
    assert "browser" in hint and "Allow" in hint
    assert len(hint) < 200  # one or two lines above the page


@pytest.mark.parametrize("window", ["webkit.py", "__main__.py"])
def test_both_windows_show_the_hint_once_the_browser_opens(window):
    tree = ast.parse((SRC / "nadare" / "signin" / window).read_text())
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == "on_page":
            body = ast.unparse(fn)
            break
    else:
        raise AssertionError("on_page not found")
    branch = body.split("open_browser", 1)[1].split("elif", 1)[0]
    assert "show_hint(" in branch, window
    assert "bridge.BROWSER_HINT" in (SRC / "nadare" / "signin" / window).read_text()
