# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Optional OS-keyring token storage with a documented plaintext fallback.

Tokens are never logged and never written to ``config.json``. When the
``keyring`` package and a working backend are present, tokens live in the
system keyring (Secret Service / KWallet / macOS Keychain / Windows Credential
Manager). Otherwise :class:`SecretStore` falls back to ``secrets.json`` beside
the config, created ``0600``: file permissions are the *only* protection there,
so the fallback is best-effort and is logged once at WARNING level.

Account credentials (the CZN launcher refresh token) must not use that
fallback: they construct ``SecretStore(allow_fallback=False)``, for which a
missing/failed keyring means *nothing is persisted*. Set
``NADARE_NO_KEYRING=1`` to disable the keyring entirely, which then means
"never remember" for account credentials; the plaintext fallback stays
available only for non-account data.
"""

from __future__ import annotations

import json
import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path

from . import atomicfile, paths, sealed

SERVICE = "nadare-launcher"


def service_name() -> str:
    """The keyring service: an unstable build keeps its own sign-ins (rotating tokens)."""
    from . import channel

    return SERVICE + channel.suffix()
FALLBACK_NAME = "secrets.json"

#: Account-id namespace used before accounts were scoped per consumer/kind.
#: Kept so a token written by an older Nadare is still readable.
LEGACY_KIND = "token"


class SecretStoreError(RuntimeError):
    """Storing or reading a token failed."""


def _log() -> object:
    # Imported lazily so importing this module never requires logging setup.
    try:
        from .logging import get_logger

        return get_logger("nadare.secrets")
    except Exception:  # pragma: no cover - logging is stdlib, this is belt+braces
        import logging

        return logging.getLogger("nadare.secrets")


#: Backends that keep account credentials unencrypted (or nowhere). A login must never go there
#: (#962); ``module.ClassName`` of the backend or of any member of a chain.
_UNSAFE_BACKENDS = frozenset(
    {
        "keyrings.alt.file.PlaintextKeyring",
        "keyrings.alt.pyfs.PlaintextKeyring",
        "keyring.backends.null.Keyring",
    }
)


def _backend_name(backend: object) -> str:
    return f"{type(backend).__module__}.{type(backend).__name__}"


def _unsafe_backend(backend: object) -> bool:
    members = getattr(backend, "backends", None)
    if members is not None:
        return any(_unsafe_backend(member) for member in members)
    return _backend_name(backend) in _UNSAFE_BACKENDS


def _keyring_module() -> object | None:
    """Return the ``keyring`` module if usable, else None."""
    if os.environ.get("NADARE_NO_KEYRING"):
        return None
    try:
        import keyring  # type: ignore
        from keyring.backends.fail import Keyring as FailKeyring  # type: ignore

        backend = keyring.get_keyring()
        if isinstance(backend, FailKeyring):
            return None
        if hasattr(backend, "backends") and not backend.backends:
            return None
        if _unsafe_backend(backend):
            return None
        return keyring
    except Exception:
        return None


def _keyring_unreachable() -> bool:
    """True when a keyring is installed and wanted but looking it up crashed.

    That is different from "no keyring on this machine": a login saved earlier may still be
    there, so a delete that cannot reach it must not look like it worked (#958).
    """
    if os.environ.get("NADARE_NO_KEYRING"):
        return False
    try:
        import keyring  # type: ignore
    except Exception:  # noqa: BLE001 - not installed: nothing could have been saved
        return False
    try:
        keyring.get_keyring()
    except Exception:  # noqa: BLE001
        return True
    return False


def _is_missing_secret(exc: BaseException) -> bool:
    """True for the keyring's "no such entry" error, which delete may ignore.

    Anything else (a locked keyring, a backend failure) must surface so
    callers do not believe a token was removed when it was not.
    """
    try:
        from keyring.errors import PasswordDeleteError  # type: ignore

        if isinstance(exc, PasswordDeleteError):
            return True
    except Exception:  # pragma: no cover - keyring is optional
        pass
    return isinstance(exc, KeyError)


class SecretStore:
    """A tiny ``profile -> token`` store.

    ``available`` is True when the OS keyring is in use. The fallback is still
    fully functional; callers that prefer not to persist plaintext can check
    :attr:`secure` and ask the user to log in each time.
    """

    def __init__(
        self,
        path: Path | None = None,
        *,
        allow_fallback: bool = True,
        kind: str = LEGACY_KIND,
        legacy_fallback: bool = True,
        sealed: bool = False,
    ) -> None:
        self._keyring = _keyring_module()
        self._path = path or (paths.config_dir() / FALLBACK_NAME)
        self._allow_fallback = allow_fallback
        #: Scopes the account id per consumer/backend so two stores sharing a
        #: profile name (and the one plaintext file) cannot collide.
        self._kind = str(kind) or LEGACY_KIND
        #: Also read and delete the unscoped ``token:`` id. Off for a consumer that never wrote
        #: it: that id is the CZN login's current one, and must not be touched from outside (#960).
        self._legacy_fallback = legacy_fallback
        #: Also keep a copy sealed by ``systemd-creds`` and read it first: in Steam's Gaming
        #: Mode the keyring cannot be unlocked, and only that copy opens there (#2279).
        self.sealed = bool(sealed)
        self._lock = threading.Lock()
        self._warned = False

    # ---- capability --------------------------------------------------------
    @property
    def keyring_available(self) -> bool:
        """Whether a usable OS keyring backend was found in this process (#2283)."""
        return self._keyring is not None

    @property
    def secure(self) -> bool:
        # Without a keyring, a sealed copy alone keeps a login only where sealing works.
        return self._keyring is not None or (self.sealed and sealed.available())

    @property
    def available(self) -> bool:
        return self.secure or self._allow_fallback

    def _warn_fallback(self) -> None:
        if self._warned:
            return
        self._warned = True
        _log().warning(
            "keyring unavailable; storing tokens in %s with mode 0600 (plaintext). "
            "Install python-keyring and a Secret Service backend for real protection.",
            self._path,
        )

    def _account(self, profile: str) -> str:
        return f"{self._kind}:{profile}"

    @staticmethod
    def _legacy_account(profile: str) -> str:
        return f"{LEGACY_KIND}:{profile}"

    def _accounts(self, profile: str) -> list[str]:
        """The scoped account id, plus the legacy one when it differs."""
        account = self._account(profile)
        legacy = self._legacy_account(profile)
        if account == legacy or not self._legacy_fallback:
            return [account]
        return [account, legacy]

    # ---- keyring path ------------------------------------------------------
    def _kget(self, account: str) -> str | None:
        global _unlock_refused
        try:
            value = self._keyring.get_password(service_name(), account)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            _unlock_refused = default_collection_locked() is True
            raise SecretStoreError(f"keyring read failed: {exc}") from exc
        _unlock_refused = False
        return value or None

    def _kset(self, account: str, token: str) -> None:
        try:
            self._keyring.set_password(service_name(), account, token)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreError(f"keyring write failed: {exc}") from exc

    def _kdel(self, account: str) -> None:
        try:
            self._keyring.delete_password(service_name(), account)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            if _is_missing_secret(exc):
                # Deleting a token that is not there is success.
                return
            raise SecretStoreError(f"keyring delete failed: {exc}") from exc

    # ---- plaintext fallback ------------------------------------------------
    def _load_file(self) -> dict[str, str]:
        self._ensure_private()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreError(f"cannot read {self._path}: {exc}") from exc
        if not isinstance(raw, dict):
            # Valid JSON that is not an object (a truncated write, a tampered
            # file, a bad backup restore) must not read as "no saved tokens":
            # callers would believe the user has no login and overwrite it.
            raise SecretStoreError(
                f"cannot read {self._path}: expected a JSON object, got {type(raw).__name__}"
            )
        return {str(k): str(v) for k, v in raw.items()}

    def _ensure_private(self) -> None:
        """Re-assert 0600 on an existing fallback file before reading it.

        The file may predate this store or have been restored by a backup tool
        with laxer permissions; reading (and later writing) it world-readable
        would defeat the only protection the fallback has.
        """
        want = stat.S_IRUSR | stat.S_IWUSR
        try:
            mode = stat.S_IMODE(self._path.stat().st_mode)
        except OSError:
            return
        if mode == want:
            return
        try:
            os.chmod(self._path, want)
        except OSError:
            return
        _log().warning("tightened %s permissions to 0600 (was %s)", self._path, oct(mode))

    def _save_file(self, data: dict[str, str]) -> None:
        text = json.dumps(data, indent=2, sort_keys=True) + "\n"
        atomicfile.write(self._path, text, mode=0o600, make_parent=True)

    # ---- public API --------------------------------------------------------
    def get(self, profile: str, *, background: bool = False) -> str | None:
        """The saved secret, or None. A locked keyring asks the user to unlock it.

        ``background`` is for checks that repeat on their own: once an unlock was refused they
        raise instead of asking again, until the keyring is unlocked some other way.
        """
        if self.sealed:
            account = self._account(profile)
            value = sealed.unseal(account)
            if value is not None:
                return value
            if self._keyring is None:
                return None
            value = self._get(profile, background)
            if value is not None:
                sealed.seal(account, value)  # saved before #2279: Gaming Mode can read it next
            return value
        return self._get(profile, background)

    def has_sealed_copy(self, profile: str) -> bool:
        """Whether a sealed copy is kept for ``profile``, whether or not it opens here (#2364)."""
        if not self.sealed:
            return False
        try:
            return sealed.path_for(self._account(profile)).is_file()
        except OSError:
            return False

    def _get(self, profile: str, background: bool = False) -> str | None:
        accounts = self._accounts(profile)
        if self._keyring is not None:
            # With no default collection nothing was ever saved, and get_password would create
            # it first: gcr's "Choose password for new keyring" dialog, blocking a status read
            # until it is answered (#1419). Only a proven absence skips the read.
            if default_collection_exists() is False:
                return None
            if background and _unlock_refused and default_collection_locked() is True:
                raise SecretStoreError("the keyring is locked and unlocking it was refused")
            for account in accounts:
                value = self._kget(account)
                if value is not None:
                    return value
            return None
        if not self._allow_fallback:
            if _keyring_unreachable():
                raise SecretStoreError("the keyring cannot be reached; a login may be saved there")
            return None
        self._warn_fallback()
        with self._lock:
            data = self._load_file()
            for account in accounts:
                if account in data:
                    return data[account]
            return None

    def set(self, profile: str, token: str) -> None:
        if not token:
            self.delete(profile)
            return
        account = self._account(profile)
        if self.sealed:
            self._set_sealed(account, token)
            return
        if self.secure:
            self._kset(account, token)
            return
        if not self._allow_fallback:
            raise SecretStoreError("no keyring available and plaintext fallback disabled")
        self._warn_fallback()
        with self._lock, atomicfile.locked(self._path):
            data = self._load_file()
            data[account] = token
            self._save_file(data)

    def _set_sealed(self, account: str, token: str) -> None:
        from . import steamdeck  # not at import time: it reads the config module

        kept = sealed.seal(account, token)
        if not kept:
            # A token that changes on every use (CZN) makes an older sealed copy dead, and it is
            # read before the keyring: drop it so the keyring's new value is the one read.
            try:
                sealed.remove(account)
            except OSError as exc:
                raise SecretStoreError(f"cannot remove the older sealed copy: {exc}") from exc
        if self._keyring is None or (kept and steamdeck.in_game_mode()):
            # In Gaming Mode a keyring write may wait on an unlock prompt nobody can see.
            if not kept:
                raise SecretStoreError("no keyring available and this machine cannot seal")
            return
        try:
            self._kset(account, token)
        except SecretStoreError:
            if not kept:
                raise
            _log().info("keyring write failed; the sealed copy holds the login")

    def delete(self, profile: str) -> None:
        if self.sealed:
            try:
                sealed.remove(self._account(profile))
            except OSError as exc:
                raise SecretStoreError(f"cannot remove the sealed copy: {exc}") from exc
        accounts = self._accounts(profile)
        if self._keyring is not None:
            # With no default collection there is nothing to delete, and any
            # keyring call would create it (and pop a password dialog) first.
            if default_collection_exists() is False:
                return
            for account in accounts:
                self._kdel(account)
            return
        if not self._allow_fallback:
            if _keyring_unreachable():
                raise SecretStoreError("the keyring cannot be reached; a saved login stays")
            return
        with self._lock, atomicfile.locked(self._path):
            data = self._load_file()
            removed = False
            for account in accounts:
                if data.pop(account, None) is not None:
                    removed = True
            if removed:
                self._save_file(data)

    def profiles(self) -> list[str]:
        """Profile names that currently have a stored token (fallback only)."""
        if self.secure or not self._allow_fallback:
            return []
        prefixes = (f"{self._kind}:", f"{LEGACY_KIND}:")
        with self._lock:
            return [
                key.split(":", 1)[1]
                for key in self._load_file()
                if any(key.startswith(prefix) for prefix in prefixes)
            ]


def _secret_service_state(backend: object, name: str) -> tuple[bool, str] | None:
    """Look at the Secret Service default collection *without* prompting.

    ``keyring.get_password`` creates the default collection when it is missing
    and unlocks it when locked, which opens a password dialog on GNOME/Cinnamon
    and blocks until it is answered. A diagnostic must not do that (#162), so
    this only reads whether the collection exists and whether it is locked.
    Returns None when the backend is not the Secret Service one, so the caller
    falls back to the generic probe.
    """
    members = getattr(backend, "backends", None) or [backend]
    if not any(
        type(b).__module__.startswith("keyring.backends.SecretService") for b in members
    ):
        return None
    try:
        import secretstorage  # type: ignore
        from secretstorage.exceptions import ItemNotFoundException  # type: ignore
    except Exception:  # noqa: BLE001 - let the generic probe report it
        return None
    try:
        bus = secretstorage.dbus_init()
    except Exception as exc:  # noqa: BLE001
        return False, f"{name} cannot reach the Secret Service ({exc.__class__.__name__}: {exc})"
    try:
        try:
            collection = secretstorage.Collection(bus)
        except ItemNotFoundException:
            return False, (
                f"{name}: no default keyring exists yet; it is created, with a password "
                "prompt, the first time a login is remembered"
            )
        locked = collection.is_locked()
    except Exception as exc:  # noqa: BLE001
        return False, f"{name} cannot read the default collection ({exc.__class__.__name__}: {exc})"
    finally:
        try:
            bus.close()
        except Exception:  # noqa: BLE001
            pass
    if locked:
        return True, f"{name} (default keyring is locked; you will be asked to unlock it)"
    return True, name


def _ask_default_collection(
    backend: object, question: Callable[[object], bool], missing: bool | None
) -> bool | None:
    """``question`` asked of the Secret Service default collection, never prompting.

    ``missing`` when the service has no default collection. ``None`` for anything that does not
    answer it: not the Secret Service backend, no ``secretstorage``, bus unreachable, an
    unexpected error.
    """
    members = getattr(backend, "backends", None) or [backend]
    if not any(
        type(b).__module__.startswith("keyring.backends.SecretService") for b in members
    ):
        return None
    try:
        import secretstorage  # type: ignore
        from secretstorage.exceptions import ItemNotFoundException  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    try:
        bus = secretstorage.dbus_init()
    except Exception:  # noqa: BLE001
        return None
    try:
        try:
            collection = secretstorage.Collection(bus)
        except ItemNotFoundException:
            return missing
        return question(collection)
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            bus.close()
        except Exception:  # noqa: BLE001
            pass


def _secret_service_collection(backend: object) -> bool | None:
    """Exactly whether the Secret Service default collection exists, no prompting."""
    return _ask_default_collection(backend, lambda _collection: True, missing=False)


#: The user (or the desktop) refused to unlock the keyring the last time it was asked.
_unlock_refused = False


def default_collection_locked() -> bool | None:
    """Whether the default collection is locked, without prompting; ``None`` when unknown."""
    module = _keyring_module()
    if module is None:
        return None
    try:
        backend = module.get_keyring()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - unknown
        return None
    return _ask_default_collection(
        backend, lambda collection: bool(collection.is_locked()), missing=None
    )


def default_collection_exists() -> bool | None:
    """Whether the Secret Service default collection exists, without prompting.

    ``True`` when it exists (locked or not), ``False`` only when the service is
    reachable and has no default collection yet, and ``None`` when this cannot
    be told. Callers must treat ``None`` like "unknown" and keep their old
    behaviour; only ``False`` proves there is no entry to read or delete.
    """
    module = _keyring_module()
    if module is None:
        return None
    try:
        backend = module.get_keyring()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - unknown, not proof of absence
        return None
    return _secret_service_collection(backend)


#: How long ``doctor`` waits for the Secret Service before saying it is not responding. A D-Bus
#: service that is advertised but cannot start (a headless or SSH session) otherwise blocks for the
#: bus daemon's own two-minute activation timeout.
KEYRING_PROBE_TIMEOUT = 8.0


def keyring_diagnosis(timeout: float | None = None) -> tuple[bool, str]:
    """Why the OS keyring is (not) usable, in one line; gives up after ``timeout`` seconds."""
    import threading

    limit = KEYRING_PROBE_TIMEOUT if timeout is None else timeout
    box: list[tuple[bool, str]] = []

    def probe() -> None:
        try:
            box.append(_keyring_diagnosis_unbounded())
        except Exception as exc:  # noqa: BLE001 - a probe must never take doctor down
            box.append((False, f"keyring probe failed ({exc.__class__.__name__}: {exc})"))

    worker = threading.Thread(target=probe, name="nadare-keyring-probe", daemon=True)
    worker.start()
    worker.join(limit)
    if box:
        return box[0]
    return False, (
        f"Secret Service not responding after {limit:g} s "
        "(is a keyring daemon running and unlocked in this session?)"
    )


def _keyring_diagnosis_unbounded() -> tuple[bool, str]:
    """Why the OS keyring is (not) usable, in one line for ``doctor``/bug reports.

    Distinguishes the cases users hit: the package missing from the bundle, no
    Secret Service/KWallet on the session bus, and a service that is running but
    has no default collection (e.g. KWallet with no wallet created).
    """
    if os.environ.get("NADARE_NO_KEYRING"):
        return False, "disabled by NADARE_NO_KEYRING"
    try:
        import keyring  # type: ignore
        from keyring.backends.fail import Keyring as FailKeyring  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return False, f"keyring package not available ({exc.__class__.__name__}: {exc})"
    try:
        backend = keyring.get_keyring()
    except Exception as exc:  # noqa: BLE001
        return False, f"no keyring backend ({exc.__class__.__name__}: {exc})"
    name = f"{backend.__class__.__module__}.{backend.__class__.__name__}"
    if isinstance(backend, FailKeyring) or (
        hasattr(backend, "backends") and not backend.backends
    ):
        return False, "no usable backend: is a Secret Service / KWallet running? (" + name + ")"
    state = _secret_service_state(backend, name)
    if state is not None:
        return state
    try:
        keyring.get_password("nadare-keyring-probe", "probe")
    except Exception as exc:  # noqa: BLE001
        return False, (
            f"{name} cannot open a collection ({exc.__class__.__name__}: {exc}); "
            "create/unlock the default wallet (e.g. KWallet Manager or Seahorse)"
        )
    return True, name

