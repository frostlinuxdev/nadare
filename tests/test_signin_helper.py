# SPDX-License-Identifier: GPL-3.0-or-later
"""Finding, installing, running and removing the one-click sign-in window."""

from __future__ import annotations

import hashlib
import io
import sys
import tarfile
import textwrap
from pathlib import Path

import pytest

from nadare.core import signin_helper
from nadare.core.events import Cancel, Cancelled

EXE = signin_helper.EXECUTABLE


@pytest.fixture(autouse=True)
def data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    # By default the web engine is "not importable", so the downloaded copy is what counts.
    monkeypatch.setattr(signin_helper, "_module_available", lambda: False)
    # nor is the desktop's own web engine, whatever this machine has installed
    monkeypatch.setattr(signin_helper, "system_window", lambda: None)
    return tmp_path


def _tarball(tmp_path: Path, members: dict[str, bytes], *, mode: int = 0o755) -> Path:
    path = tmp_path / "helper.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))
    return path


def _pin(archive: Path, version: str = "1") -> signin_helper.Pin:
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    return signin_helper.Pin(
        version=version,
        url=f"https://github.com/o/r/releases/download/x/{archive.name}",
        sha256=sha,
        size=archive.stat().st_size,
    )


def _fake_download(archive: Path):
    def download(url, dest, *, expected_sha256, **_kw):
        data = archive.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            from nadare.core import download as dl

            raise dl.IntegrityError("mismatch")
        Path(dest).write_bytes(data)

    return download


def _install(tmp_path, monkeypatch, members, version="1"):
    archive = _tarball(tmp_path, members)
    monkeypatch.setattr(signin_helper.download, "download", _fake_download(archive))
    pin = _pin(archive, version)
    return pin, signin_helper.install(pin)


def test_nothing_is_found_before_the_download(tmp_path):
    archive = _tarball(tmp_path, {f"{EXE}/{EXE}": b"x"})
    assert signin_helper.command(_pin(archive)) is None
    assert not signin_helper.is_installed(_pin(archive))


def test_a_source_install_with_the_web_engine_uses_its_own_copy(monkeypatch, tmp_path):
    monkeypatch.setattr(signin_helper, "_module_available", lambda: True)
    archive = _tarball(tmp_path, {f"{EXE}/{EXE}": b"x"})
    assert signin_helper.command(_pin(archive)) == [sys.executable, "-m", "nadare.signin"]


def test_install_unpacks_the_pinned_helper(tmp_path, monkeypatch):
    members = {f"{EXE}/{EXE}": b"#!/bin/sh\n", f"{EXE}/lib.so": b"l"}
    pin, where = _install(tmp_path, monkeypatch, members)
    assert where == signin_helper.install_dir(pin)
    assert signin_helper.command(pin) == [str(where / EXE)]
    assert signin_helper.is_installed(pin)
    assert signin_helper.size_on_disk() > 0


def test_a_download_that_does_not_match_the_pin_is_not_installed(tmp_path, monkeypatch):
    archive = _tarball(tmp_path, {f"{EXE}/{EXE}": b"x"})
    monkeypatch.setattr(signin_helper.download, "download", _fake_download(archive))
    pin = _pin(archive)
    bad = signin_helper.Pin(pin.version, pin.url, "0" * 64, pin.size)
    with pytest.raises(signin_helper.HelperError, match="checksum"):
        signin_helper.install(bad)
    assert not signin_helper.root().exists() or not any(signin_helper.root().iterdir())


def test_an_unpublished_helper_cannot_be_installed():
    with pytest.raises(signin_helper.HelperError, match="not available"):
        signin_helper.install(signin_helper.Pin("1", "", "", 0))


def test_a_helper_hosted_elsewhere_is_refused():
    pin = signin_helper.Pin("1", "https://evil.example/h.tar.gz", "0" * 64, 1)
    with pytest.raises(signin_helper.HelperError, match="hosted"):
        signin_helper.install(pin)


def test_an_archive_that_escapes_its_folder_is_refused(tmp_path, monkeypatch):
    with pytest.raises(signin_helper.HelperError):
        _install(tmp_path, monkeypatch, {f"{EXE}/{EXE}": b"x", "../escape": b"x"})
    assert not (tmp_path / "data" / "escape").exists()


def test_an_archive_without_the_program_is_refused(tmp_path, monkeypatch):
    with pytest.raises(signin_helper.HelperError, match="layout"):
        _install(tmp_path, monkeypatch, {"other/thing": b"x"})


def test_a_new_version_replaces_the_old_one(tmp_path, monkeypatch):
    old, old_dir = _install(tmp_path, monkeypatch, {f"{EXE}/{EXE}": b"old"}, version="1")
    new, new_dir = _install(tmp_path, monkeypatch, {f"{EXE}/{EXE}": b"new"}, version="2")
    assert not old_dir.exists() and new_dir.exists()
    assert not signin_helper.is_installed(old) and signin_helper.is_installed(new)


def test_installing_removes_only_old_helpers(tmp_path, monkeypatch):
    # #2004 F5: the cleanup after an install used to remove every folder beside the helper.
    old, old_dir = _install(tmp_path, monkeypatch, {f"{EXE}/{EXE}": b"old"}, version="1")
    base = signin_helper.root()
    (base / "my-backup").mkdir()
    (base / "my-backup" / "note.txt").write_text("keep me")
    (base / "notes.txt").write_text("keep me too")
    new, new_dir = _install(tmp_path, monkeypatch, {f"{EXE}/{EXE}": b"new"}, version="2")
    assert not old_dir.exists() and new_dir.exists()
    assert (base / "my-backup" / "note.txt").read_text() == "keep me"
    assert (base / "notes.txt").read_text() == "keep me too"


def test_a_changed_file_is_not_trusted(tmp_path, monkeypatch):
    pin, where = _install(tmp_path, monkeypatch, {f"{EXE}/{EXE}": b"x"})
    (where / signin_helper.MARKER).write_text("0" * 64)
    assert signin_helper.command(pin) is None


def test_remove_frees_the_space(tmp_path, monkeypatch):
    pin, _ = _install(tmp_path, monkeypatch, {f"{EXE}/{EXE}": b"x" * 1000})
    assert signin_helper.remove() >= 1000
    assert not signin_helper.root().exists() and signin_helper.size_on_disk() == 0
    assert signin_helper.remove() == 0


# ---- running it ------------------------------------------------------------------------------
def _script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "fake_helper.py"
    head = "import json, sys, time\nreq = json.loads(sys.stdin.readline())\n"
    path.write_text(head + textwrap.dedent(body))
    return [sys.executable, str(path)]


def test_run_returns_the_token(tmp_path):
    cmd = _script(tmp_path, 'print(json.dumps({"ok": True, "token": "T" + req["state"]}))\n')
    token = signin_helper.run(cmd, "https://members.netmarble.com/auth", "STATE1234567890")
    assert token == "TSTATE1234567890"


def test_a_closed_window_is_its_own_error(tmp_path):
    cmd = _script(tmp_path, 'print(json.dumps({"ok": False, "reason": "closed"}))\n')
    with pytest.raises(signin_helper.HelperClosed):
        signin_helper.run(cmd, "https://members.netmarble.com/auth", "S" * 16)


@pytest.mark.parametrize(
    "body",
    [
        'print("garbage")\n',
        "sys.exit(3)\n",
        'print(json.dumps({"ok": False, "reason": "timeout"}))\n',
        'print(json.dumps({"ok": True}))\n',
    ],
)
def test_a_helper_that_fails_says_so(tmp_path, body):
    with pytest.raises(signin_helper.HelperError) as info:
        signin_helper.run(_script(tmp_path, body), "https://members.netmarble.com/a", "S" * 16)
    assert not isinstance(info.value, signin_helper.HelperClosed)


def test_the_answer_counts_even_if_the_helper_then_crashes(tmp_path):
    body = 'print(json.dumps({"ok": True, "token": "TOK"}), flush=True)\n'
    cmd = _script(tmp_path, body + "import os; os.kill(os.getpid(), 5)\n")
    assert signin_helper.run(cmd, "https://members.netmarble.com/a", "S" * 16) == "TOK"


def test_cancel_stops_the_helper(tmp_path):
    cmd = _script(tmp_path, "time.sleep(60)\n")
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        signin_helper.run(cmd, "https://members.netmarble.com/a", "S" * 16, cancel=cancel)


def test_a_helper_that_never_answers_times_out(tmp_path):
    cmd = _script(tmp_path, "time.sleep(60)\n")
    with pytest.raises(signin_helper.HelperError, match="too long"):
        signin_helper.run(cmd, "https://members.netmarble.com/a", "S" * 16, timeout=0.5)


def test_in_flatpak_the_web_engine_runs_without_its_own_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(signin_helper.sandbox, "in_flatpak", lambda: True)
    cmd = _script(
        tmp_path,
        "import os\n"
        'flag = os.environ.get("QTWEBENGINE_DISABLE_SANDBOX", "")\n'
        'print(json.dumps({"ok": True, "token": flag}))\n',
    )
    assert signin_helper.run(cmd, "https://members.netmarble.com/a", "S" * 16) == "1"


# ---- asking before the first download --------------------------------------------------------
PUBLISHED = signin_helper.Pin(
    "1", "https://github.com/o/r/releases/download/x/h.tar.gz", "a" * 64, 1
)
UNPUBLISHED = signin_helper.Pin("1", "", "", 0)


def test_the_download_is_offered_once_a_release_publishes_it():
    assert signin_helper.offer_needed({}, PUBLISHED)
    assert not signin_helper.offer_needed({}, UNPUBLISHED)  # nothing to offer yet


def test_an_answer_is_remembered():
    assert not signin_helper.offer_needed({signin_helper.CHOICE_KEY: "download"}, PUBLISHED)
    assert not signin_helper.offer_needed({signin_helper.CHOICE_KEY: "paste"}, PUBLISHED)
    assert signin_helper.wanted({signin_helper.CHOICE_KEY: "download"}, PUBLISHED)
    assert not signin_helper.wanted({signin_helper.CHOICE_KEY: "paste"}, PUBLISHED)
    assert not signin_helper.wanted({}, PUBLISHED)


def test_nothing_is_offered_when_a_helper_is_already_there(monkeypatch):
    monkeypatch.setattr(signin_helper, "_module_available", lambda: True)
    assert not signin_helper.offer_needed({}, PUBLISHED)


def test_a_wanted_helper_that_was_never_published_is_not_wanted():
    assert not signin_helper.wanted({signin_helper.CHOICE_KEY: "download"}, UNPUBLISHED)


# The window is Nadare's own and could serve any publisher's page: nothing the user sees, and
# nothing it leaves on disk, is named after a company it does not belong to.
def _helper_texts() -> list[str]:
    import ast
    import json

    import nadare
    from nadare.gui import signin_offer

    root = Path(nadare.__file__).parent
    tree = ast.parse((root / "signin" / "__main__.py").read_text(encoding="utf-8"))
    title = next(
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", "") == "TITLE" for t in node.targets)
    )
    keys = json.loads((root / "assets" / "locales" / "en.json").read_text(encoding="utf-8"))
    window_keys = [k for k in keys if "sign-in window" in k.lower()]
    return [title, signin_offer.TITLE, signin_offer.QUESTION, *window_keys]


def test_the_helper_is_not_named_after_a_publisher():
    texts = _helper_texts()
    assert len(texts) >= 5
    for text in texts:
        assert "netmarble" not in text.lower(), text
    assert "netmarble" not in signin_helper.CHOICE_KEY
    assert "netmarble" not in str(signin_helper.root()).lower()
    assert signin_helper.root().name == "signin"
