# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Signing in, the terms, and minting or restoring a game session.

Split out of :mod:`nadare.backends.czn.backend`; the code is unchanged.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from ....core.backends import (
    BackendError,
)
from ....core.events import Event
from .shared import (
    TERMS_URL,
    _live_set,
    _register_ephemeral,
    _unlink_quietly,
)

log = logging.getLogger("nadare.backends.czn.backend")

AUTH_MODULE = "nadare.backends.czn.auth"

#: ``_restore_code`` when the keyring could not be read (locked, no Secret Service, D-Bus
#: down). Negative so it never collides with an auth-worker exit code (#2090).
RESTORE_KEYRING_UNREADABLE = -1
KEYRING_UNREADABLE_MESSAGE = (
    "Could not read the saved STOVE login: the system keyring is locked or not available here. "
    "Unlock it, or open Nadare once from the desktop so it keeps a copy for shortcuts, then "
    "press Launch again. Not logged in yet? Log in first."
)
#: No Secret Service in this process and no sealed copy: most often nothing was saved yet, else
#: the login is in a keyring only the desktop session can open (#2283, #2362).
NO_KEYRING_HERE_MESSAGE = (
    "No saved STOVE login was found here. Not logged in yet? Log in first. If you logged in "
    "from the desktop before, the system keyring is not available in this session: open "
    "Nadare once from the desktop so it keeps a copy for shortcuts, then press Launch again."
)
#: No Secret Service here, and the sealed copy did not open: systemd-creds can fail for a moment,
#: or its key changed (as after a reinstall), when the login has to be made again (#2364, #2366).
SEALED_UNREADABLE_MESSAGE = (
    "A saved STOVE login is here, but this system could not open it. Press Launch again; if it "
    "still does not open (its key changes after a reinstall, for example), log in again."
)
NOTHING_SAVED_MESSAGE = (
    "No STOVE login is saved on this device yet. Log in once; Remember me keeps it after that."
)
NO_KEYRING_MESSAGE = (
    "Remember me needs a system keyring (Secret Service), and none is available, so a login "
    "lasts only until Nadare closes. Log in again, or install and start a keyring service."
)


class AuthMixin:
    """Mixin for :class:`CznBackend`; see the module text."""

    def _session_info(self) -> dict[str, Any] | None:
        try:
            d = json.loads(self._session_path().read_text())
            exp = int(d.get("expire_time", "0")) // 1000
            nickname = str(d.get("member_nickname") or "")
            if nickname == "0":
                nickname = ""
            return {
                "path": str(self._session_path()),
                "expires_at": exp,
                "valid": bool(d.get("access_token")) and exp > time.time(),
                "nickname": nickname,
            }
        except Exception:
            return None

    # ---- login -------------------------------------------------------------
    def login(self) -> None:
        with self._rotation_lock(wait=10):
            self._login_unlocked()

    def _login_unlocked(self) -> None:
        png = self._qr_png()
        png.unlink(missing_ok=True)
        self._auth_dir().mkdir(parents=True, exist_ok=True)
        # A successful login supersedes any startup restore for this process.
        self._restore_attempted = True
        session = self._session()
        # M2: auth must be able to write --out even before the stub exists.
        session.parent.mkdir(parents=True, exist_ok=True)
        # M1: the game token minted by login must not outlive the operation.
        _register_ephemeral(session)
        try:
            code, handoff = self._run_auth(
                ["login", "--out", str(session), "--qr-timeout", "300", "--qr-png", str(png)]
            )
            # M2: renew() already rotated and handed off the credential before a
            # later step (e.g. write_session_json) could fail; ingest it first so
            # a successful STOVE rotation is never dropped.
            if handoff:
                self._save_credential(handoff["refresh_token"], handoff.get("member_no"))
        finally:
            png.unlink(missing_ok=True)
            _unlink_quietly(session)
        if code != 0:
            self._fail_auth("login", code)
        self.ctx.emit(Event("done", "Logged in to STOVE"))

    def _require_login_for_terms(self) -> None:
        if not self._refresh_token:
            raise BackendError("Log in to STOVE first, then Nadare can show the terms.", 3)

    def _keep_terms_handoff(self, handoff: dict[str, str] | None) -> None:
        """Store the rotated credential, but never one that belongs to another account."""
        if not handoff:
            return
        member = handoff.get("member_no") or ""
        if self._member_no and member and member != self._member_no:
            self._forget_credential()
            raise BackendError(
                "The STOVE account changed since you logged in. Log in again.", 3
            )
        self._save_credential(handoff["refresh_token"], member or self._member_no)

    def terms(self) -> dict[str, Any]:
        """The terms this account still has to agree to.

        Returns ``{"pending", "documents", "missing", "member_no"}``: ``missing`` lists pending
        terms STOVE gave no text for (the caller must not ask the user to agree while any), and
        ``member_no`` names the account these terms were read for. Renews the login (STOVE
        rotates the token), so it runs under the same lock as a launch. Nothing is agreed here.
        """
        with self._rotation_lock(wait=30):
            self._adopt_newer_credential()
            self._require_login_for_terms()
            events: list[dict[str, Any]] = []
            code, handoff = self._run_auth(["terms"], collect=events)
            self._keep_terms_handoff(handoff)
        if code != 0:
            self._fail_auth("terms", code)
        found = [e for e in events if e.get("event") == "terms"]
        documents = found[-1].get("documents") if found else None
        if not found or not isinstance(documents, list):
            raise BackendError(
                "STOVE did not return the game's terms. Try again in a minute, or open "
                + TERMS_URL
                + " in your browser.",
                2,
            )
        missing = found[-1].get("missing")
        return {
            "pending": bool(found[-1].get("pending")),
            "documents": documents,
            "missing": missing if isinstance(missing, list) else [],
            "member_no": self._member_no,
        }

    def accept_terms(self, expect_member: str | None = None) -> None:
        """Agree to the game's terms for this account. Call only after the user said yes.

        ``expect_member`` is the account :meth:`terms` showed; if another account is logged in
        by now nothing is sent.
        """
        with self._rotation_lock(wait=30):
            self._adopt_newer_credential()
            self._require_login_for_terms()
            if expect_member and self._member_no and str(self._member_no) != str(expect_member):
                raise BackendError(
                    "A different STOVE account is logged in now. Open the terms again.", 3
                )
            code, handoff = self._run_auth(["accept-terms", "--agree"])
            self._keep_terms_handoff(handoff)
        if code != 0:
            self._fail_auth("accept the terms", code)
        self.ctx.emit(Event("done", "Terms accepted"))

    def _run_auth(
        self, args: list[str], collect: list[dict[str, Any]] | None = None
    ) -> tuple[int, dict[str, str] | None]:
        """Run the auth worker and read its 0600 credential handoff."""
        self._last_auth_error = None
        handoff = self._handoff_path()
        # ``credential.json.tmp`` is the worker's write-then-replace staging
        # file and holds the same rotating token: sweep it with the handoff.
        leftovers = (
            handoff,
            handoff.with_name(handoff.name + ".tmp"),
            self._input_path(),
        )
        for leftover in leftovers:
            _unlink_quietly(leftover)
        try:
            self._stage_input_credential()
            try:
                code = self._run_module(
                    AUTH_MODULE,
                    [*args, "--json"],
                    parse_json=True,
                    collect=collect,
                    extra_env=self._auth_env(),
                )
            except BaseException:
                # A rotation already handed off must survive a cancel/crash.
                data = self._read_handoff_credential()
                member = (data or {}).get("member_no") or ""
                # As after a normal end: another account's rotation is never kept as this one.
                if data and not (self._member_no and member and member != self._member_no):
                    self._save_credential(data["refresh_token"], data.get("member_no"))
                raise
            return code, self._read_handoff_credential()
        finally:
            # Never leave the credential handoff on disk, even if the worker
            # crashed or we are cancelled mid-run.
            for leftover in leftovers:
                _unlink_quietly(leftover)

    def _mint_session(self) -> int:
        """One refresh + game-token exchange; writes the ephemeral session."""
        with self._rotation_lock(wait=60):
            self._adopt_newer_credential()
            try:
                code = self._mint_session_unlocked()
            except BaseException:
                _unlink_quietly(self._session())  # a cancel leaves no live game token either
                raise
        if code != 0:
            # The worker may have written session.json before a later step failed; nothing
            # downstream registers it for cleanup yet, so a failed mint must not leave a live
            # game token behind (#916).
            _unlink_quietly(self._session())
        return code

    def _mint_session_unlocked(self) -> int:
        code, handoff = self._run_auth(["token", "--out", str(self._session())])
        if code == 3 and not handoff:
            # STOVE rejected the refresh token (44010): the stored chain is dead.
            # Drop it everywhere, or a fresh backend would adopt it again and
            # status() would keep reporting a login that every launch refutes.
            self._forget_credential()
            return code
        if not handoff:
            return code
        # M2: a rotation handed off before a later network step failed must
        # still be kept, or STOVE has already invalidated the previous token.
        member = handoff.get("member_no") or ""
        if self._member_no and member and member != self._member_no:
            # Checked before anything is adopted, also when the worker failed: a rotation that
            # names another account is never kept as this one (#959).
            self._forget_credential()
            # The worker wrote session.json before the mismatch was detected;
            # remove the game token so launch() cannot start with it.
            _unlink_quietly(self._session())
            self._notify_mismatch()
            return 3
        # A handoff without a member number keeps the one already known.
        self._save_credential(handoff["refresh_token"], member or self._member_no)
        return code

    def restore(self) -> bool:
        """Restore a remembered session, at most once per process start.

        A keyring-backed credential is refreshed exactly once and checked for
        identity continuity. A network error leaves the user logged out with
        no retry loop; a member-number mismatch wipes the credential and asks
        for a new QR login.
        """
        if self._restore_attempted:
            return self._restored
        self._restore_attempted = True
        if not self._refresh_token and self._remember_enabled():
            cred, unreadable = self._load_credential_checked()
            if unreadable:
                # A locked or unreachable keyring is not an answer: the next Launch reads
                # it again instead of failing until Nadare restarts (#2090).
                self._restore_attempted = False
                self._restore_code = RESTORE_KEYRING_UNREADABLE
                return False
            if cred:
                self._refresh_token = cred["refresh_token"]
                self._member_no = cred["member_no"] or None
                _live_set(self.ctx.name, cred["refresh_token"], cred["member_no"])
        if not self._refresh_token:
            self._restore_code = 0
            return False
        self._restore_code = self._mint_session()
        if self._restore_code != 0:
            # No automatic retry. A dead chain (3) stays logged out; any other failure
            # (maintenance, no network, an odd STOVE answer) passes, so the next Launch
            # reads the saved login again instead of failing until Nadare restarts (#2090).
            self._refresh_token = None
            if self._restore_code != 3:
                self._restore_attempted = False
            return False
        self._restored = True
        return True

    def _raise_login_required(self) -> None:
        """Explain why a launch has no usable login, without a dead-end message."""
        if self._restore_code == 4:
            raise BackendError(
                "Could not refresh the saved STOVE login because there is no "
                "internet connection. Reconnect and press Launch again.",
                4,
            )
        if self._restore_code == 3:
            self._fail_in_maintenance(3)  # a live maintenance window, not a dead login (#2155)
            raise BackendError(
                "The saved STOVE login expired or was used elsewhere. Log in again.",
                3,
            )
        if self._restore_code == 5:
            raise BackendError(self.TERMS_MESSAGE, 5)
        if self._restore_code == RESTORE_KEYRING_UNREADABLE:
            store = self._store()
            if not getattr(store, "keyring_available", True):
                has_sealed = getattr(store, "has_sealed_copy", None)
                if has_sealed is not None and has_sealed(self.ctx.name):
                    raise BackendError(SEALED_UNREADABLE_MESSAGE, 3)
                raise BackendError(NO_KEYRING_HERE_MESSAGE, 3)
            raise BackendError(KEYRING_UNREADABLE_MESSAGE, 3)
        if self._restore_code > 0:
            # A saved login exists but its refresh failed some other way (maintenance,
            # an odd STOVE answer): say what happened, not "log in first" (#2090).
            self._fail_auth("token refresh", self._restore_code)
        if self._remember_enabled():
            # Say which of the two Remember-me dead ends this is (#2090).
            if not self._store().secure:
                raise BackendError(NO_KEYRING_MESSAGE, 3)
            raise BackendError(NOTHING_SAVED_MESSAGE, 3)
        raise BackendError("log in first, or turn on 'Remember me on this device'", 3)
