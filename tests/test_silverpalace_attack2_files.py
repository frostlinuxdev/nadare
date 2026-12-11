# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Round 2: the binding and version files as the real launcher and odd files leave them.

Round 1 made both reads non-blocking and taught ``_read_binding`` to check the digest line.
That read is now the *only* thing standing between Play and a corrupt file, and it must
also accept what the publisher's own launcher writes, or Nadare rewrites (or refuses) a file
it should have left alone.

"""

from __future__ import annotations

import hashlib
import json

import pytest
from _backend_helpers import make_context

from nadare.core import backends
from nadare.core import silverpalace_launcher as spl
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"

#: A JSON line nested deeper than the parser can recurse; ~60 KiB, under both file limits.
DEEP = "[" * 60_000


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)


@pytest.fixture
def prefix(tmp_path):
    root = tmp_path / "prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return root


@pytest.fixture
def backend(tmp_path, prefix, monkeypatch):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    (b.install_dir() / "SilverPalaceClient.exe").write_bytes(b"exe")
    monkeypatch.setattr(type(b), "_launcher_running", lambda self: False)
    return b


def _fake_launcher(monkeypatch, prefix):
    exe = spl.launcher_path(prefix)

    def ensure(pfx, **_kw):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"stub")
        return exe

    monkeypatch.setattr(spl, "ensure_launcher", ensure)
    return exe


def _binding_text(line: str, digest: str | None = None) -> str:
    digest = hashlib.sha256(line.encode("utf-8")).hexdigest() if digest is None else digest
    return line + "\n" + digest


def _entry_line(prefix, game) -> str:
    entry = [{"SilverPalacerPath": sp.windows_path(prefix, game), "version": 1}]
    return json.dumps(entry, separators=(",", ":"))


# ------------------------------------------------------- hostile JSON must not escape
def test_a_deeply_nested_version_file_does_not_crash_play(backend, monkeypatch):
    """A 60 KiB file of ``[`` is not a JSON object; ``json.loads`` raises RecursionError.

    The reader catches only ``ValueError`` and ``UnicodeDecodeError`` (``json.JSONDecodeError``
    is a ``ValueError``), so the recursion error leaves ``read_game_conf`` and Play dies with a
    traceback instead of "cannot prepare the launcher". ``gameversion._read_small``'s callers
    catch ``RecursionError`` for exactly this reason.
    """
    _fake_launcher(monkeypatch, backend.prefix())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.write_text(DEEP + "\n" + hashlib.sha256(DEEP.encode()).hexdigest(), encoding="utf-8")
    assert sp.read_game_conf(backend.install_dir()) is None
    assert backend._direct_argv(backend.direct_target())


def test_a_deeply_nested_version_file_does_not_crash_update(backend):
    """Install, Update and Repair run the same reader through ``_refuse_downgrade``."""
    backend._write_version_file("1.0.0.0", "silverpalace")
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.write_text(DEEP + "\n" + hashlib.sha256(DEEP.encode()).hexdigest(), encoding="utf-8")
    # Nothing readable in it, so it must not look like an installed version either.
    backend._refuse_downgrade("1.0.0.0")


def test_a_deeply_nested_binding_does_not_crash_play(backend, monkeypatch, tmp_path):
    """The binding is inside the prefix; the game can write it."""
    _fake_launcher(monkeypatch, backend.prefix())
    path = spl.binding_path(backend.prefix())
    path.parent.mkdir(parents=True)
    path.write_text(DEEP + "\n" + hashlib.sha256(DEEP.encode()).hexdigest(), encoding="utf-8")
    assert spl.write_binding(backend.prefix(), tmp_path / "game") is True
    assert backend._direct_argv(backend.direct_target())


# ------------------------------------------ what the publisher's launcher writes for real
def test_a_binding_with_spaces_and_its_own_digest_is_left_alone(prefix, tmp_path):  # held
    """JSON spacing is not part of the format; the same folder is the same folder."""
    game = tmp_path / "g"
    line = json.dumps([{"version": 1, "SilverPalacerPath": sp.windows_path(prefix, game)}])
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_text(_binding_text(line), encoding="utf-8")
    assert spl.write_binding(prefix, game) is False
    assert path.read_text(encoding="utf-8").split("\n")[0] == line


def test_a_binding_without_a_digest_line_is_replaced(prefix, tmp_path):  # held
    # A launcher that writes only the JSON line: Nadare replaces it with the two-line form.
    game = tmp_path / "g"
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_text(_entry_line(prefix, game), encoding="utf-8")
    assert spl.write_binding(prefix, game) is True
    line, digest = path.read_text(encoding="utf-8").split("\n")
    assert digest == hashlib.sha256(line.encode("utf-8")).hexdigest()


def test_an_uppercase_digest_binding_is_left_alone(prefix, tmp_path):  # held
    game = tmp_path / "g"
    line = _entry_line(prefix, game)
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_text(
        _binding_text(line, hashlib.sha256(line.encode()).hexdigest().upper()), encoding="utf-8"
    )
    assert spl.write_binding(prefix, game) is False


def test_a_crlf_binding_whose_digest_covers_the_line_is_replaced(prefix, tmp_path):  # held
    """A Windows writer that hashed the line, then wrote it with CRLF.

    The digest no longer matches the line as it now reads, so Nadare rewrites the file; it is
    harmless (the launcher gets a file it trusts), just a write on every Play.
    """
    game = tmp_path / "g"
    line = _entry_line(prefix, game)
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_bytes((line + "\r\n" + hashlib.sha256(line.encode()).hexdigest() + "\r\n").encode())
    assert spl.write_binding(prefix, game) is True
    written = path.read_text(encoding="utf-8")
    assert written.count("\n") == 1 and "\r" not in written


def test_a_crlf_binding_whose_digest_covers_the_cr_is_left_alone(prefix, tmp_path):  # held
    # The other CRLF form: the launcher hashed the line including the carriage return.
    game = tmp_path / "g"
    line = _entry_line(prefix, game) + "\r"
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_bytes((line + "\n" + hashlib.sha256(line.encode()).hexdigest()).encode())
    before = path.read_bytes()
    assert spl.write_binding(prefix, game) is False
    assert path.read_bytes() == before


def test_a_bom_in_the_binding_is_replaced(prefix, tmp_path):  # held
    game = tmp_path / "g"
    line = _entry_line(prefix, game)
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf" + _binding_text(line).encode())
    assert spl.write_binding(prefix, game) is True
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_extra_fields_in_the_binding_entry_are_kept(prefix, tmp_path):  # held
    """The launcher may keep more than the path; a matching entry is not rewritten."""
    game = tmp_path / "g"
    entry = [{"SilverPalacerPath": sp.windows_path(prefix, game), "version": 1, "channel": "a"}]
    line = json.dumps(entry, separators=(",", ":"))
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_text(_binding_text(line), encoding="utf-8")
    assert spl.write_binding(prefix, game) is False
    assert json.loads(path.read_text(encoding="utf-8").split("\n")[0])[0]["channel"] == "a"


def test_a_binding_path_that_is_a_folder_refuses_play_with_a_message(  # held
    backend, monkeypatch, tmp_path
):
    # Nothing can be written there; the launcher would not find the game. A BackendError with a
    # readable message is what Play shows, not a traceback.
    from nadare.core.backends import BackendError

    _fake_launcher(monkeypatch, backend.prefix())
    spl.binding_path(backend.prefix()).mkdir(parents=True)
    with pytest.raises(BackendError, match="binding"):
        backend._direct_argv(backend.direct_target())
