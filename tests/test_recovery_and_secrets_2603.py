# SPDX-License-Identifier: GPL-3.0-or-later
"""#2603: recovery records survive, planted links are not followed, logins are told truthfully."""

from __future__ import annotations

import json

import pytest
import test_czn_credentials as czn
from test_czn_credentials import fake_keyring, make_backend_context  # noqa: F401
from test_patch_game_build import (  # noqa: F401 - fixture reuse
    NEW,
    PATCH_ID,
    built,
    env,
)
from test_settings_lock_async import _move_setup, _settle, qapp  # noqa: F401 - fixture reuse
from test_sophon import Build, servers  # noqa: F401 - fixture reuse
from test_sophon_superseded import GAME_OLD, _pkg

from nadare.backends import launcher
from nadare.core import backends, patches, patchops, relocate, secrets, sophon
from nadare.gui.settings_parts import move


@pytest.mark.parametrize("own_record", [False, True])
def test_a_failed_move_forgets_only_its_own_record(
    tmp_path, qapp, monkeypatch, own_record  # noqa: F811
):
    page, config, _src, _parent, texts = _move_setup(tmp_path, qapp, monkeypatch)
    forgotten = []
    monkeypatch.setattr(move, "_forget_move", lambda config, name: forgotten.append(name))

    def refuse(*args, **kwargs):
        raise relocate.RelocateError("disk full")

    if own_record:
        monkeypatch.setattr(relocate, "move_tree", refuse)
    else:
        monkeypatch.setattr(move, "_record_move", refuse)
    try:
        page.move_button.click()
        _settle(qapp)
        assert any("disk full" in text for text in texts)
        assert bool(forgotten) is own_record
    finally:
        page.deleteLater()
        qapp.processEvents()


def test_an_interrupted_patch_is_undone_before_another_build_is_refused(
    built, monkeypatch  # noqa: F811
):
    order = []
    real = patches.recover
    monkeypatch.setattr(patches, "recover", lambda root: order.append(root) or real(root))
    built["build"]["now"] = NEW
    with pytest.raises(backends.BackendError):
        patchops.apply(built["backend"], PATCH_ID)
    assert order == [built["root"]]


def test_the_quiet_helper_replaces_a_planted_link(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("mine")
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / launcher.QUIET_NAME).symlink_to(victim)
    target = launcher._stage_quiet_helper(folder)
    assert victim.read_text() == "mine"
    assert target.read_bytes() == launcher.QUIET_PREBUILT.read_bytes()
    assert not target.is_symlink()


def test_a_linked_users_folder_is_not_followed_out_of_the_prefix(tmp_path):
    outside = tmp_path / "outside"
    (outside / "steamuser").mkdir(parents=True)
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    (prefix / "drive_c" / "users").symlink_to(outside)
    folder = launcher._wine_user_dir(prefix)
    assert folder.resolve().is_relative_to(prefix.resolve())


def test_a_linked_older_file_list_deletes_nothing(servers, tmp_path):  # noqa: F811
    root = tmp_path / "game"
    old, new = Build({"game.exe": b"v1"}), Build({"game.exe": b"v2"})
    servers(old)
    servers(new)
    sophon.sync_package(_pkg(old, "zzz-3.2.0", GAME_OLD), root)
    (root / "save.dat").write_text("mine")
    planted = tmp_path / "list"
    planted.write_text("save.dat\n")
    ledger = root / sophon.STATE_DIR / "sophon-zzz-3.2.0.files"
    ledger.unlink()
    ledger.symlink_to(planted)
    sophon.sync_package(_pkg(new, "zzz-3.3.0", GAME_OLD), root)
    assert (root / "game.exe").read_bytes() == b"v2"
    assert (root / "save.dat").read_text() == "mine"


def test_a_crashed_keyring_is_not_the_same_as_no_login(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets, "_keyring_module", lambda: None)
    path = tmp_path / "secrets.json"
    store = secrets.SecretStore(path, allow_fallback=False)
    monkeypatch.setattr(secrets, "_keyring_unreachable", lambda: False)
    assert store.get("g") is None
    monkeypatch.setattr(secrets, "_keyring_unreachable", lambda: True)
    with pytest.raises(secrets.SecretStoreError, match="cannot be reached"):
        store.get("g")


def test_a_store_without_fallback_never_reads_the_plaintext_file(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets, "_keyring_module", lambda: None)
    path = tmp_path / "secrets.json"
    path.write_text(json.dumps({"token:g": "x"}))
    assert secrets.SecretStore(path, allow_fallback=False).profiles() == []
    assert secrets.SecretStore(path).profiles() == ["g"]


@pytest.mark.parametrize("member, kept", [("99", False), ("42", True)])
def test_a_crashed_session_start_leaves_no_session_and_no_foreign_login(
    make_backend_context, tmp_path, fake_keyring, monkeypatch, member, kept  # noqa: F811
):
    backend = czn._cred_backend(make_backend_context, tmp_path, remember=True)
    backend._save_credential(czn.SENTINEL, "42")
    czn.TestEphemeralSession()._launchable(backend, tmp_path, monkeypatch)
    session = backend._session()

    def crash(*args, **kwargs):
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text("live token")
        raise RuntimeError("the worker died")

    monkeypatch.setattr(backend, "_run_module", crash)
    monkeypatch.setattr(
        backend,
        "_read_handoff_credential",
        lambda: {"refresh_token": "next-token", "member_no": member},
    )
    with pytest.raises(RuntimeError, match="died"):
        backend._mint_session()
    assert not session.exists()
    assert (backend._refresh_token == "next-token") is kept
