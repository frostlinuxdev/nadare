# SPDX-License-Identifier: GPL-3.0-or-later
"""A remembered Netmarble login also works in Steam's Gaming Mode (#2279).

In Gaming Mode the keyring is locked or not running, and its unlock prompt never shows under
gamescope, so a login remembered in Desktop Mode was asked for again. The login now also keeps a
copy sealed by ``systemd-creds --user`` (bound to this machine and this user, never plain text),
read before the keyring. The sign-in window starts with Chromium's GPU off in Gaming Mode, where
it drew a blank page.
"""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest

from nadare.backends import nmlogin
from nadare.core import sandbox, sealed, signin_helper, steamdeck
from nadare.core import secrets as core_secrets
from nadare.core.secrets import SecretStore, SecretStoreError


class _FakeKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}
        self.calls = 0

    def get_password(self, service, account):
        self.calls += 1
        return self.store.get((service, account))

    def set_password(self, service, account, value):
        self.calls += 1
        self.store[(service, account)] = value

    def delete_password(self, service, account):
        self.calls += 1
        del self.store[(service, account)]


class _FakeCreds:
    """Stands in for ``systemd-creds``: 'seals' by tagging the text with the credential name."""

    def __init__(self, *, works: bool = True) -> None:
        self.works = works
        self.argvs: list[list[str]] = []
        self.inputs: list[str] = []

    def __call__(self, argv, *, input=None, **kwargs):  # noqa: A002 - subprocess's name
        self.argvs.append(list(argv))
        self.inputs.append(input or "")
        if not self.works:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unsupported")
        name = next(a for a in argv if a.startswith("--name="))[len("--name=") :]
        if "encrypt" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=f"SEALED|{name}|{input}", stderr="")
        tag, sealed_name, text = (input or "").split("|", 2)
        if tag != "SEALED" or sealed_name != name:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="bad name")
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")


@pytest.fixture
def creds(tmp_path, monkeypatch):
    fake = _FakeCreds()
    monkeypatch.setattr(sealed, "_run", fake)
    monkeypatch.setattr(sealed, "_available", None)
    monkeypatch.setattr(sealed, "folder", lambda: tmp_path / "sealed")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(steamdeck, "in_game_mode", lambda environ=None: False)
    return fake


@pytest.fixture
def keyring_(monkeypatch):
    kr = _FakeKeyring()
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: kr)
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: None)
    return kr


def _store(tmp_path: Path) -> SecretStore:
    return SecretStore(
        tmp_path / "secrets.json",
        allow_fallback=False,
        kind="netmarble",
        legacy_fallback=False,
        sealed=True,
    )


# ---- the sealed copy -------------------------------------------------------------------
def test_sealing_passes_the_secret_on_stdin_and_keeps_a_private_file(tmp_path, creds):
    assert sealed.seal("netmarble:mongil", "tok-123") is True
    argv = creds.argvs[0]
    assert argv[:3] == ["systemd-creds", "--user", "encrypt"]
    assert all("tok-123" not in part for part in argv)
    assert creds.inputs[0] == "tok-123"
    files = list((tmp_path / "sealed").iterdir())
    assert len(files) == 1
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert "tok-123" in files[0].read_text()  # the fake does not encrypt; the real one does
    assert sealed.unseal("netmarble:mongil") == "tok-123"
    assert all("tok-123" not in part for part in creds.argvs[1])


def test_each_account_has_its_own_sealed_name(tmp_path, creds):
    assert sealed.credential_name("netmarble:a") != sealed.credential_name("netmarble:b")
    name = sealed.credential_name("netmarble:../we ird")
    assert name.replace("-", "").isalnum()
    sealed.seal("netmarble:a", "one")
    # A file copied over another account's does not open under that account's name.
    (tmp_path / "sealed").joinpath(sealed.file_name("netmarble:b")).write_text(
        sealed.path_for("netmarble:a").read_text()
    )
    assert sealed.unseal("netmarble:b") is None


def test_no_systemd_creds_means_no_sealed_copy(tmp_path, monkeypatch, creds):
    creds.works = False
    assert sealed.seal("netmarble:mongil", "tok") is False
    assert not (tmp_path / "sealed").exists() or not any((tmp_path / "sealed").iterdir())

    def missing(argv, **kwargs):
        raise FileNotFoundError("systemd-creds")

    monkeypatch.setattr(sealed, "_run", missing)
    assert sealed.seal("netmarble:mongil", "tok") is False

    def slow(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 20)

    monkeypatch.setattr(sealed, "_run", slow)
    assert sealed.seal("netmarble:mongil", "tok") is False


def test_nothing_sealed_reads_nothing_without_running_anything(creds):
    assert sealed.unseal("netmarble:mongil") is None
    assert creds.argvs == []


def test_flatpak_seals_on_the_host(monkeypatch, creds):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    sealed.seal("netmarble:mongil", "tok")
    assert creds.argvs[0][:2] == ["flatpak-spawn", "--host"]
    assert "systemd-creds" in creds.argvs[0]


def test_remove_deletes_the_file(creds):
    sealed.seal("netmarble:mongil", "tok")
    sealed.remove("netmarble:mongil")
    assert not sealed.path_for("netmarble:mongil").exists()
    sealed.remove("netmarble:mongil")  # already gone: fine


# ---- SecretStore with a sealed copy ----------------------------------------------------
def test_a_login_is_kept_in_both_and_read_from_the_sealed_copy_first(tmp_path, creds, keyring_):
    store = _store(tmp_path)
    store.set("mongil", "session-json")
    assert list(keyring_.store.values()) == ["session-json"]
    keyring_.calls = 0
    assert store.get("mongil") == "session-json"
    assert keyring_.calls == 0  # Gaming Mode: the keyring may only answer with an unseen prompt


def test_a_login_saved_before_gets_its_sealed_copy_on_the_next_read(tmp_path, creds, keyring_):
    keyring_.store[(core_secrets.service_name(), "netmarble:mongil")] = "older-session"
    store = _store(tmp_path)
    assert store.get("mongil") == "older-session"
    assert sealed.unseal("netmarble:mongil") == "older-session"


def test_in_gaming_mode_the_keyring_is_not_written(tmp_path, monkeypatch, creds, keyring_):
    monkeypatch.setattr(steamdeck, "in_game_mode", lambda environ=None: True)
    store = _store(tmp_path)
    store.set("mongil", "session-json")
    assert keyring_.calls == 0
    assert store.get("mongil") == "session-json"


def test_without_a_keyring_the_sealed_copy_is_enough(tmp_path, monkeypatch, creds):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: None)
    store = _store(tmp_path)
    assert store.secure
    store.set("mongil", "session-json")
    assert store.get("mongil") == "session-json"
    assert not (tmp_path / "secrets.json").exists()  # still never plain text


def test_with_neither_nothing_is_kept(tmp_path, monkeypatch, creds):
    creds.works = False
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: None)
    store = _store(tmp_path)
    with pytest.raises(SecretStoreError):
        store.set("mongil", "session-json")
    assert store.get("mongil") is None
    assert not (tmp_path / "secrets.json").exists()


def test_a_keyring_write_failure_is_fine_when_sealed(tmp_path, monkeypatch, creds, keyring_):
    def locked(*args):
        raise RuntimeError("locked")

    monkeypatch.setattr(keyring_, "set_password", locked)
    store = _store(tmp_path)
    store.set("mongil", "session-json")
    assert store.get("mongil") == "session-json"


def test_delete_removes_both(tmp_path, creds, keyring_):
    store = _store(tmp_path)
    store.set("mongil", "session-json")
    store.delete("mongil")
    assert keyring_.store == {}
    assert not sealed.path_for("netmarble:mongil").exists()
    assert store.get("mongil") is None


def test_other_stores_never_seal(tmp_path, creds, keyring_):
    store = SecretStore(tmp_path / "secrets.json", allow_fallback=False)
    store.set("default", "czn-token")
    assert store.get("default") == "czn-token"
    store.delete("default")
    assert creds.argvs == []


def test_the_netmarble_login_uses_the_sealed_copy():
    assert nmlogin._store().sealed is True


# ---- the sign-in window in Gaming Mode -------------------------------------------------
def test_gaming_mode_starts_the_sign_in_window_without_gpu(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(steamdeck, "in_game_mode", lambda environ=None: True)
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--lang=de")
    flags = signin_helper._env()["QTWEBENGINE_CHROMIUM_FLAGS"].split()
    assert "--lang=de" in flags
    assert "--disable-gpu" in flags


def test_the_desktop_keeps_the_gpu(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(steamdeck, "in_game_mode", lambda environ=None: False)
    monkeypatch.delenv("QTWEBENGINE_CHROMIUM_FLAGS", raising=False)
    assert "--disable-gpu" not in signin_helper._env().get("QTWEBENGINE_CHROMIUM_FLAGS", "")


# ---- CZN keeps its remembered login the same way ---------------------------------------
def test_a_failed_seal_drops_the_older_sealed_copy(tmp_path, creds, keyring_):
    # CZN's refresh token changes on every use: an older sealed copy read first would be dead.
    store = SecretStore(tmp_path / "secrets.json", allow_fallback=False, sealed=True)
    store.set("default", "refresh-1")
    creds.works = False
    store.set("default", "refresh-2")
    assert not sealed.path_for("token:default").exists()
    creds.works = True
    assert store.get("default") == "refresh-2"


def test_czn_keeps_its_login_sealed_under_the_same_account(tmp_path, monkeypatch, creds, keyring_):
    from nadare.backends.czn.backend_parts import credentials

    monkeypatch.setattr(core_secrets.paths, "config_dir", lambda: tmp_path)
    store = credentials.credential_store()
    assert store.sealed is True
    store.set("default", '{"refresh_token": "r1"}')
    # The keyring entry keeps its pre-#2279 id, so older logins and #960 are unchanged.
    assert (core_secrets.service_name(), "token:default") in keyring_.store
    assert sealed.unseal("token:default") == '{"refresh_token": "r1"}'


def test_czn_reads_a_remembered_login_without_the_keyring_in_gaming_mode(
    tmp_path, monkeypatch, creds, keyring_
):
    from nadare.backends.czn.backend_parts import credentials

    monkeypatch.setattr(core_secrets.paths, "config_dir", lambda: tmp_path)
    credentials.credential_store().set("default", '{"refresh_token": "r1", "uid": "7"}')
    monkeypatch.setattr(steamdeck, "in_game_mode", lambda environ=None: True)
    keyring_.calls = 0
    cred = credentials._read_keyring("default")
    assert cred is not None and cred["refresh_token"] == "r1"
    assert keyring_.calls == 0


def test_without_a_keyring_a_login_is_kept_only_where_sealing_works(tmp_path, monkeypatch, creds):
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: None)
    creds.works = False
    assert _store(tmp_path).secure is False  # Remember me must not promise what it cannot keep
    assert _store(tmp_path).secure is False
    assert len(creds.argvs) == 1  # probed once


def test_with_a_keyring_secure_needs_no_probe(tmp_path, creds, keyring_):
    assert _store(tmp_path).secure is True
    assert creds.argvs == []


@pytest.mark.parametrize("collection", [False, None, True])
def test_czn_logout_removes_the_sealed_copy_even_without_a_keyring_collection(
    tmp_path, monkeypatch, creds, keyring_, collection
):
    # #2322 security 6: with no default keyring collection (Gaming Mode, a fresh desktop), logging
    # out of CZN skipped the delete, so the sealed login signed the player back in next start.
    from types import SimpleNamespace

    from nadare.backends.czn.backend_parts import credentials

    monkeypatch.setattr(core_secrets.paths, "config_dir", lambda: tmp_path)
    store = credentials.credential_store()
    store.set("default", '{"refresh_token": "r1"}')
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: collection)
    keyring_.calls = 0
    me = SimpleNamespace(ctx=SimpleNamespace(name="default"), _store=lambda: store)
    assert credentials.CredentialsMixin._delete_credential(me) is True
    assert sealed.unseal("token:default") is None
    if collection is False:
        assert keyring_.calls == 0  # a keyring call would pop a new-keyring dialog


def test_a_damaged_sealed_copy_reads_as_none_and_the_keyring_answers(tmp_path, creds, keyring_):
    store = _store(tmp_path)
    store.set("czn", "tok-1")
    path = next(sealed.folder().iterdir())
    path.write_bytes(b"\xff\xfe\x00 not text")
    assert store.get("czn") == "tok-1"


def test_a_link_in_place_of_the_sealed_copy_is_not_followed(tmp_path, creds):
    assert sealed.seal("acc", "tok-1")
    path = sealed.path_for("acc")
    elsewhere = tmp_path / "elsewhere"
    path.rename(elsewhere)
    path.symlink_to(elsewhere)
    assert sealed.unseal("acc") is None
