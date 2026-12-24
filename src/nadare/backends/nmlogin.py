# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Netmarble sign-in for Nadare games (see :mod:`nadare.core.netmarble`).

``login()`` opens Netmarble's own sign-in page in the user's browser and waits for the
user to paste the address the browser ends on (the GUI shows a paste box, see
:func:`submit_paste`); no password passes through Nadare. The launcher
token it yields is kept in memory for the session and, with "Remember me", in the OS
keyring only (never in a plaintext file). ``launch()`` hands it to the game as
``NMAUTH_TOKEN`` and syncs the matching device key into the Wine prefix.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import webbrowser
from typing import Any

from ..core import netmarble, signin_helper, steamdeck
from ..core.backends import BackendError
from ..core.events import Cancelled, Event
from ..core.netmarble import Session
from ..core.secrets import SecretStore, SecretStoreError

log = logging.getLogger(__name__)

#: Why a launch has no usable login. Exit code 3 matches the other login-gated games.
LOGIN_REQUIRED = "Log in to Netmarble first (the Log in button), then launch again."
LOGIN_EXPIRED = "Your Netmarble sign-in has expired. Log in again."
KEYRING_UNREADABLE = (
    "Could not read the saved Netmarble sign-in: the system keyring is locked or not available "
    "here. Unlock it, or open Nadare once from the desktop so it keeps a copy for shortcuts, "
    "then launch again. Not signed in yet? Use the Log in button first."
)
KEYRING_NOTICE = (
    "Remember me needs a working system keyring (Secret Service / KWallet); "
    "this sign-in will not be kept after Nadare closes."
)

_LOCK = threading.Lock()
#: Sessions signed in during this process, by profile name.
_LIVE: dict[str, Session] = {}
#: Google and Apple sign-in go through a browser, which Steam's Gaming Mode may not show (#2279).
GAME_MODE_HINT = (
    "In Gaming Mode, Google and Apple sign-in may open a browser you cannot see. If that "
    "happens, sign in once in Desktop Mode with Remember me on; Gaming Mode then uses that login."
)
#: Keyring reads, once per process (``status()`` polls; the keyring must not).
_CACHE: dict[str, Session | None] = {}
#: Bumped whenever a profile's saved login is wiped, so a save that was already running can tell
#: its write landed after the wipe and take it back (#956).
_WIPES: dict[str, int] = {}


def _store() -> SecretStore:
    """Token storage that refuses the plaintext fallback."""
    # The sealed copy lets a login remembered in Desktop Mode open in Gaming Mode (#2279).
    return SecretStore(allow_fallback=False, kind="netmarble", legacy_fallback=False, sealed=True)


def _encode(session: Session) -> str:
    return json.dumps(
        {
            "token": session.token,
            "expires_at": session.expires_at,
            "player_id": session.player_id,
            "device_key": session.device_key,
            "name": session.name,
        }
    )


def _decode(raw: str | None) -> Session | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return Session(
            token=str(data["token"]),
            expires_at=int(data["expires_at"]),
            player_id=str(data.get("player_id", "")),
            device_key=str(data["device_key"]),
            name=str(data.get("name", "")),
        )
    except (ValueError, KeyError, TypeError):
        return None


class _PasteInbox:
    """Where the GUI hands a running ``login()`` the address the user pasted.

    Once the login stops waiting (signed in, timed out, cancelled or replaced) the inbox
    is closed under ``_LOCK``, so a late paste is refused instead of "accepted" and lost."""

    def __init__(self, state: str) -> None:
        self.state = state
        self._token: str | None = None
        self._closed = False
        self._ready = threading.Event()

    def offer(self, text: str) -> str | None:
        with _LOCK:
            if self._closed or self._token is not None:
                return NOTHING_WAITING
        try:
            token = netmarble.token_from_paste(text, self.state)
        except netmarble.NetmarbleError as exc:
            return str(exc)
        with _LOCK:
            if self._closed or self._token is not None:
                return NOTHING_WAITING
            self._token = token
            self._ready.set()
        return None

    def _close_locked(self) -> None:
        self._closed = True
        self._ready.set()

    def close(self) -> None:
        with _LOCK:
            self._close_locked()

    def wait(self, timeout: float, cancel) -> str:  # type: ignore[no-untyped-def]
        deadline = time.monotonic() + timeout
        while True:
            with _LOCK:
                if cancel.cancelled:
                    self._close_locked()
                    raise Cancelled()
                if self._token is not None and not self._closed:
                    self._close_locked()
                    return self._token
                if self._closed:
                    raise netmarble.NetmarbleError("a newer sign-in took over from this one")
                if time.monotonic() >= deadline:
                    self._close_locked()
                    raise netmarble.NetmarbleError("timed out waiting for the pasted address")
            self._ready.wait(0.05)


#: Paste boxes of the logins waiting right now, by profile name.
_INBOXES: dict[str, _PasteInbox] = {}

NOTHING_WAITING = "This sign-in is no longer waiting. Press Log in to start a new one."


def submit_paste(profile: str, text: str) -> str | None:
    """Hand the address the user pasted to the profile's running ``login()``.

    Returns ``None`` when it was accepted, else a message to show next to the paste box."""
    with _LOCK:
        inbox = _INBOXES.get(profile)
    if inbox is None:
        return NOTHING_WAITING
    return inbox.offer(text)


def reset_process_state() -> None:
    """Forget the in-memory sessions and cached keyring reads (tests, logout everywhere)."""
    with _LOCK:
        _LIVE.clear()
        _CACHE.clear()
        _WIPES.clear()
        for inbox in _INBOXES.values():
            inbox._close_locked()
        _INBOXES.clear()


def _note_wipe(name: str) -> None:
    with _LOCK:
        _WIPES[name] = _WIPES.get(name, 0) + 1


class NetmarbleLoginMixin:
    """Mix into a backend (before its base class) to give it a Netmarble login."""

    supports_login = True
    supports_remember_me = True
    #: Signs in through Netmarble's window (the GUI offers the one-click helper for it).
    signin_window = True
    #: Seconds the sign-in page is waited for.
    login_timeout = 900.0

    # Provided by the backend this is mixed into.
    ctx: Any

    @staticmethod
    def submit_login_paste(profile: str, text: str) -> str | None:
        """Hand the waiting sign-in the address its browser page ended on."""
        return submit_paste(profile, text)

    @staticmethod
    def forget_persisted_login(profile: str) -> None:
        """Wipe the saved login but keep a live session, as turning Remember me off does (#917)."""
        _note_wipe(profile)
        with _LOCK:
            _CACHE[profile] = None
        _store().delete(profile)

    @staticmethod
    def forget_saved_login(profile: str) -> None:
        _note_wipe(profile)
        with _LOCK:
            _CACHE.pop(profile, None)
            _LIVE.pop(profile, None)
        _store().delete(profile)

    # ---- session ----------------------------------------------------------
    def _remember_enabled(self) -> bool:
        return bool(self.ctx.profile.get("remember_me", False))

    def _device_key(self) -> str:
        saved = str(self.ctx.profile.get("nm_device_key") or "")
        try:
            netmarble.auth_url(1, saved)  # validates the shape
            return saved
        except netmarble.NetmarbleError:
            key = netmarble.new_device_key()
            self.ctx.set("nm_device_key", key)
            return key

    def _session_checked(self, *, background: bool = False) -> tuple[Session | None, bool]:
        """The usable session, and True when a remembered sign-in could not be read (#2283).

        ``background``: a status check, which must not ask for a refused unlock again.
        """
        name = self.ctx.name
        with _LOCK:
            live = _LIVE.get(name)
            if live is not None:
                return live, False
            if not self._remember_enabled():
                return None, False
            if name in _CACHE:
                return _CACHE[name], False
            wipes = _WIPES.get(name, 0)
        # Outside the lock: this can wait on the desktop's unlock window.
        store = _store()
        try:
            raw = store.get(name, background=True) if background else store.get(name)
        except SecretStoreError as exc:
            # Type names only: the message can carry text from the keyring (#2283).
            cause = exc.__cause__
            log.warning(
                "saved login for %s could not be read: %s%s",
                name,
                type(exc).__name__,
                f" ({type(cause).__name__})" if cause is not None else "",
            )
            return None, True
        if (
            raw is None
            and not getattr(store, "keyring_available", True)
            and getattr(store, "secure", False)
        ):
            # No sealed copy yet and no Secret Service in this process (e.g. Steam shortcut):
            # do not cache as "nothing saved", and report the keyring as unreadable (#2283).
            return None, True
        saved = _decode(raw)
        with _LOCK:
            live = _LIVE.get(name)
            if live is not None:
                return live, False
            if _WIPES.get(name, 0) != wipes:
                return None, False  # forgotten while it was being read
            return _CACHE.setdefault(name, saved), False

    def _session(self) -> Session | None:
        return self._session_checked()[0]

    def _keep(self, session: Session) -> None:
        name = self.ctx.name
        with _LOCK:
            _LIVE[name] = session
            wipes = _WIPES.get(name, 0)
        if not self._remember_enabled():
            return
        store = _store()
        if not store.secure:
            self.ctx.emit(Event("status", KEYRING_NOTICE, data={"remember_unavailable": True}))
            return
        try:
            store.set(name, _encode(session))
        except SecretStoreError:
            self.ctx.emit(Event("status", KEYRING_NOTICE, data={"remember_unavailable": True}))
            return
        with _LOCK:
            wiped = _WIPES.get(name, 0) != wipes
            if not wiped:
                _CACHE[name] = session
        if wiped:
            # Remember me was turned off (or the login forgotten) while the write ran: the
            # entry it just made must not outlive that.
            try:
                store.delete(name)
            except SecretStoreError:
                self.ctx.emit(Event("status", KEYRING_NOTICE, data={"remember_unavailable": True}))

    # ---- GameBackend contract ----------------------------------------------
    def status(self):  # type: ignore[no-untyped-def]
        result = super().status()  # type: ignore[misc]
        session = self._session_checked(background=True)[0]
        expired = bool(session and netmarble.is_expired(session))
        result.data["logged_in"] = bool(session) and not expired
        # The game cannot start without a token: ask for the login before Launch.
        result.data["login_required"] = (
            result.state != "not_installed"
            and not result.data.get("storage_missing")
            and (not session or expired)
        )
        result.data["login_expired"] = expired
        if session is not None:
            result.data["account"] = session.name or session.player_id
        return result

    def _open_browser(self, url: str) -> bool:
        try:
            return bool(webbrowser.open(url))
        except Exception:  # noqa: BLE001 - a missing browser must not abort the sign-in
            return False

    def login(self) -> None:
        device_key = self._device_key()
        language = str(getattr(self.ctx.config, "data", {}).get("language") or "en")
        if steamdeck.in_game_mode():
            self.ctx.emit(Event("status", GAME_MODE_HINT))
        token = self._login_in_window(device_key, language)
        if token is None:
            token = self._login_by_paste(device_key, language)
        name = netmarble.fetch_user_name(token)
        self.ctx.cancel.raise_if_cancelled()  # a Cancel during the lookup must not still sign in
        try:
            session = netmarble.session_from_token(token, device_key, name=name)
        except netmarble.NetmarbleError as exc:
            raise BackendError(f"Netmarble sign-in failed: {exc}", 3) from exc
        self._keep(session)
        who = f" as {session.name}" if session.name else ""
        self.ctx.emit(Event("done", f"Logged in to Netmarble{who}"))

    def _login_in_window(self, device_key: str, language: str) -> str | None:
        """Sign in through the one-click helper; ``None`` when it is missing or failed."""
        cmd = signin_helper.command()
        settings = getattr(self.ctx.config, "data", None) or {}
        if cmd is None and signin_helper.wanted(settings, profile=self.ctx.name):
            self.ctx.emit(Event("step", "Downloading the Netmarble sign-in window…"))
            try:
                signin_helper.install(emit=self.ctx.emit, cancel=self.ctx.cancel)
            except (signin_helper.HelperError, OSError) as exc:
                log.warning("could not install the sign-in window: %s", exc)
                why = str(exc)
                why = why[:1].upper() + why[1:]
                self.ctx.emit(Event("status", f"{why}. Signing in through your browser instead."))
                return None
            cmd = signin_helper.command()
        if cmd is None:
            return None
        state = secrets.token_urlsafe(16)
        url = netmarble.launcher_auth_url(device_key, language, state=state)
        self.ctx.emit(Event("step", "Opening the Netmarble sign-in window…"))
        try:
            return signin_helper.run(
                cmd, url, state, cancel=self.ctx.cancel, timeout=self.login_timeout
            )
        except signin_helper.HelperClosed as exc:
            raise Cancelled() from exc
        except signin_helper.HelperTimeout as exc:
            # 15 minutes is long enough; starting a paste sign-in on top would only confuse.
            raise BackendError(f"Netmarble sign-in failed: {exc}", 3) from exc
        except (signin_helper.HelperError, OSError) as exc:
            log.warning("one-click sign-in failed: %s", exc)
            self.ctx.emit(
                Event(
                    "status",
                    f"The sign-in window did not work ({exc}). "
                    "Signing in through your browser instead.",
                )
            )
            return None

    def _login_by_paste(self, device_key: str, language: str) -> str:
        state = secrets.token_urlsafe(16)
        url = netmarble.paste_auth_url(device_key, language, state=state)
        inbox = _PasteInbox(state)
        profile = self.ctx.name
        with _LOCK:
            older = _INBOXES.get(profile)
            if older is not None:
                older._close_locked()  # its login stops waiting instead of hanging
            _INBOXES[profile] = inbox
        try:
            self.ctx.emit(Event("step", "Opening the Netmarble sign-in in your browser…"))
            opened = self._open_browser(url)
            ask = (
                "After you sign in, copy the address of the page you end on "
                "and paste it into Nadare."
            )
            if not opened:
                ask = f"Open this link in your browser to sign in: {url} . {ask}"
            self.ctx.emit(
                Event("status", ask, data={"login_url": url, "netmarble_paste": True})
            )
            try:
                token = inbox.wait(self.login_timeout, self.ctx.cancel)
            except netmarble.NetmarbleError as exc:
                raise BackendError(f"Netmarble sign-in failed: {exc}", 3) from exc
        finally:
            with _LOCK:
                inbox._close_locked()
                if _INBOXES.get(profile) is inbox:
                    del _INBOXES[profile]
        return token

    def logout(self) -> None:
        name = self.ctx.name
        _note_wipe(name)
        with _LOCK:
            _LIVE.pop(name, None)
            _CACHE[name] = None
        failed = False
        try:
            _store().delete(name)
        except SecretStoreError:
            failed = True
        if failed:
            self.ctx.emit(
                Event("status", "The saved Netmarble login could not be removed from the keyring.")
            )
            self.ctx.emit(
                Event(
                    "done",
                    "Logged out of Netmarble for this session, but the saved login could not "
                    "be removed from the keyring and will return after a restart.",
                )
            )
            return
        self.ctx.emit(Event("done", "Logged out of Netmarble"))

    def set_remember(self, enabled: bool, persist_flag: bool = True) -> None:
        enabled = bool(enabled)
        if persist_flag:
            self.ctx.set("remember_me", enabled)
        name = self.ctx.name
        if not enabled:
            _note_wipe(name)
            with _LOCK:
                _CACHE[name] = None
            try:
                _store().delete(name)
            except SecretStoreError as exc:
                raise BackendError(
                    "Could not remove the saved Netmarble login from the keyring.", 1
                ) from exc
            return
        with _LOCK:
            live = _LIVE.get(name)
        if live is not None:
            self._keep(live)

    # ---- launch ------------------------------------------------------------
    def launch_extra_args(self) -> list[str]:
        # The game reads NMAUTH_TOKEN from argv, so the token appears in
        # /proc/<pid>/cmdline while it runs (see core/netmarble.launch_args).
        session = self._session()
        return netmarble.launch_args(session) if session else []

    def launch_extra_env(self) -> dict[str, str]:
        session = self._session()
        return netmarble.launch_env(session) if session else {}

    def launch_secrets(self) -> tuple[str, ...]:
        session = self._session()
        return (session.token,) if session else ()

    def launch(self) -> int:
        target = self.direct_target()  # type: ignore[attr-defined]
        if target is None or not target.is_file():
            raise BackendError(f"game executable not found: {target}")
        session, unreadable = self._session_checked()
        if session is None:
            raise BackendError(KEYRING_UNREADABLE if unreadable else LOGIN_REQUIRED, 3)
        if netmarble.is_expired(session):
            raise BackendError(LOGIN_EXPIRED, 3)
        try:
            if netmarble.ensure_wine_device_key(self.prefix(), session.device_key):  # type: ignore[attr-defined]
                self.info("Netmarble device key synced into the Wine prefix")
        except (netmarble.NetmarbleError, OSError) as exc:
            self.info(f"could not sync the Netmarble device key: {exc}")
        return super().launch()  # type: ignore[misc]
