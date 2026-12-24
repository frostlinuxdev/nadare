# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Resumable, verified HTTP downloads.

Every download lands in ``<dest>.part`` and is only renamed onto ``dest`` once it
is complete and its size/hashes check out, so an interrupted or tampered run
never leaves a half-written game file in place. Retries use exponential backoff;
a server that supports ``Range`` lets an interrupted download resume with
``Content-Range``. Only the Python standard library is required.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import datetime
import email.utils
import errno
import hashlib
import http.client
import json
import math
import os
import random
import re
import socket
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

from .. import __version__
from . import atomicfile, crc64, tls, transfer
from .diskspace import human_size
from .events import Cancel, Emitter, Event, emitter

current_transfer = transfer.current_transfer
inherit_transfer = transfer.inherit_transfer

DEFAULT_CHUNK = 1 << 20  # 1 MiB
DEFAULT_TIMEOUT = 60
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 2.0
MAX_BACKOFF = 60.0
#: Extra delay drawn uniformly from ``[0, JITTER] * delay``, so a fleet of
#: clients that failed together does not retry in lockstep.
BACKOFF_JITTER = 0.5
#: Longest ``Retry-After`` Nadare will honour (seconds).
RETRY_AFTER_MAX = 60.0
#: 4xx statuses that mean "try again" rather than "this will never work".
_RETRYABLE_4XX = frozenset({408, 425, 429})
#: Read caps: JSON/text fetches, and downloads that declare no expected size.
#: Most of a redirect response's body Nadare will read before discarding it.
REDIRECT_DRAIN_BYTES = 64 << 10
MAX_TEXT_BYTES = 16 << 20
#: Only a guard against an endless stream: single game archives pass 8 GiB, and the disk bounds
#: the rest (audit 11-30 P01 F5, #2015).
MAX_DOWNLOAD_BYTES = 128 << 30
#: Only our own hosts count builds by this prefix (#2417, #2491).
USER_AGENT = f"nadare-launcher/{__version__} (+https://github.com/frostlinuxdev/nadare)"
GENERIC_USER_AGENT = "HTTPClient"

#: Write errors that a retry can never fix: the disk or the destination is the
#: problem, not the network.
_FATAL_WRITE_ERRNOS = frozenset(
    {
        errno.ENOSPC,
        errno.EACCES,
        errno.EROFS,
        errno.EFBIG,  # over the drive's file size limit (FAT32: 4 GiB)
        getattr(errno, "EDQUOT", errno.ENOSPC),
    }
)

#: Headers carrying credentials that must never follow a redirect off-origin.
CREDENTIAL_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


class ServerNotResponding(TimeoutError):
    """A connect to ``host`` timed out: the server never answered (#1919).

    Still a :class:`TimeoutError`, so it is retried like any timeout; the failure dialog
    names the host instead of telling an online user to check their connection.
    """

    def __init__(self, host: str, addresses: tuple[str, ...] = ()) -> None:
        at = f" at {', '.join(addresses)}" if addresses and addresses != (host,) else ""
        super().__init__(f"{host} did not answer the connection{at} (timed out)")
        self.host = host
        #: The addresses that never answered (#2216): a name's DNS may have handed this
        #: network a CDN it cannot reach.
        self.addresses = addresses


class _ConnectTimeout(TimeoutError):
    """The connect deadline passed; ``addresses`` are the ones still unanswered (#2216)."""

    def __init__(self, addresses: tuple[str, ...]) -> None:
        super().__init__("timed out")
        self.addresses = addresses


class DownloadError(RuntimeError):
    """A download failed after exhausting retries, or failed verification.

    Its text reaches the run log and the error dialog, so every URL in it is cut to
    scheme, host and path: publisher query strings, fragments and userinfo carry secrets.
    """

    before_send: bool | None = None

    def __init__(self, *args: object) -> None:
        args = tuple(public_text(a) if isinstance(a, str) else a for a in args)
        super().__init__(*args)


class HTTPStatusError(DownloadError):
    """An HTTP response outside 2xx, carrying the status, ``Retry-After`` and response headers."""

    def __init__(
        self,
        message: str,
        *,
        status: int,
        retry_after: float | None = None,
        url: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        valid = retry_after is not None and math.isfinite(retry_after) and retry_after >= 0
        self.retry_after = min(retry_after, RETRY_AFTER_MAX) if valid else None
        self.url = public_url(url) if url is not None else None
        self.host_hold: tuple[str, float] | None = None
        if url is not None and status in _HOST_PAUSE_STATUSES and self.retry_after:
            # The server asked every client to wait, not just this request (#2263).
            self.host_hold = hold_host(url, self.retry_after)
        self.headers: dict[str, str] = (
            {
                str(k).lower(): str(v)
                for k, v in headers.items()
                if str(k).lower() != "set-cookie"
            }
            if headers
            else {}
        )


class ProxyNotSupported(DownloadError):
    """The environment routes a request through a proxy type the keep-alive pool cannot use."""


class IntegrityError(DownloadError):
    """A completed download did not match the expected hash/size."""


@dataclass
class DownloadResult:
    path: Path
    size: int
    sha256: str
    sha512: str
    resumed: bool = False
    md5: str = ""
    crc32: str = ""
    crc64: int | None = None


# ---------------------------------------------------------------------------
# low-level HTTP
# ---------------------------------------------------------------------------
def user_agent(url: str) -> str:
    """Choose the default for this destination, including each redirect hop."""
    host = urllib.parse.urlsplit(url).hostname or ""
    if host == "nadare.app" or host.endswith(".nadare.app"):
        return USER_AGENT
    return GENERIC_USER_AGENT


def _request(
    url: str,
    headers: Mapping[str, str] | None = None,
    data: bytes | None = None,
) -> urllib.request.Request:
    hdrs = {"User-Agent": user_agent(url), "Accept": "*/*"}
    if headers:
        hdrs.update({str(k): str(v) for k, v in headers.items()})
    return urllib.request.Request(url, data=data, headers=hdrs)


def parse_retry_after(value: str | None) -> float | None:
    """A numeric ``Retry-After`` in seconds, capped at :data:`RETRY_AFTER_MAX`.

    A non-finite (``NaN``/``inf``) or negative value is treated as absent, so a broken
    header means the normal backoff instead of no wait at all.
    """
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        seconds = _retry_after_date(value)
        if seconds is None:
            return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, RETRY_AFTER_MAX)


def _retry_after_date(value: str) -> float | None:
    """Seconds until the HTTP-date form of ``Retry-After`` (0 once it has passed), or None."""
    try:
        when = email.utils.parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.UTC)
    return max(0.0, when.timestamp() - time.time())


#: Statuses whose ``Retry-After`` pauses every request to that host (#2263).
_HOST_PAUSE_STATUSES = frozenset({429, 503})
_host_pauses: dict[str, float] = {}
_host_pauses_lock = threading.Lock()


def _host_key(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    default = {"https": 443, "http": 80}.get(parts.scheme.lower())
    return f"{parts.scheme.lower()}://{host}:{port or default}"


def hold_host(url: str, seconds: float) -> tuple[str, float] | None:
    """Pause every request to ``url``'s host for ``seconds`` (capped); never shortens a pause.

    Returns the pause this call set, for :func:`served_host_pause`, or None when a longer one
    was already in place.
    """
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    until = time.monotonic() + min(seconds, RETRY_AFTER_MAX)
    key = _host_key(url)
    with _host_pauses_lock:
        if until > _host_pauses.get(key, 0.0):
            _host_pauses[key] = until
            return key, until
    return None


def served_host_pause(exc: BaseException) -> None:
    """The caller has just waited out ``exc``'s own Retry-After: its host pause is over.

    Without this the retry's next request would wait for the same pause a second time whenever
    the clock had not quite reached it. A longer pause set since then is kept.
    """
    hold = getattr(exc, "host_hold", None)
    if not hold:
        return
    key, until = hold
    with _host_pauses_lock:
        if _host_pauses.get(key) == until:
            del _host_pauses[key]


def host_pause_left(url: str) -> float:
    """Seconds left of the pause on ``url``'s host, 0 when there is none."""
    key = _host_key(url)
    now = time.monotonic()
    with _host_pauses_lock:
        until = _host_pauses.get(key)
        if until is not None and until <= now:
            del _host_pauses[key]
            until = None
    return 0.0 if until is None else until - now


def pause_for_host(url: str, cancel: Cancel | None) -> None:
    """Wait out a server's Retry-After on this host before asking it again (#2263)."""
    _check_cancel(cancel)
    left = host_pause_left(url)
    if left > 0:
        _sleep(left, cancel)


def clear_host_pauses() -> None:
    """Forget every host pause (tests)."""
    with _host_pauses_lock:
        _host_pauses.clear()


_GITHUB_RELEASE_HOSTS = frozenset({
    "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com",
})


def github_release_allowed(
    url: str, *, extra_hosts: tuple[str, ...] = (), subdomains: bool = False
) -> bool:
    """Check a release redirect, with additional hosts only where the caller allows them."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
    except ValueError:
        return False
    return parsed.scheme == "https" and (
        host in _GITHUB_RELEASE_HOSTS or host in extra_hosts
        or (subdomains and any(host.endswith("." + h) for h in _GITHUB_RELEASE_HOSTS))
    )


def transient_status(status: int) -> bool:
    """Whether an HTTP error status may succeed when asked again (5xx, 408, 425, 429).

    One rule for every transfer, full downloads and ranged reads alike (#1496): a 403/404 is
    permanent, and asking again only wastes time and can look like abuse.
    """
    return status >= 500 or status in _RETRYABLE_4XX


def wait(seconds: float, cancel: Cancel | None) -> None:
    """Sleep ``seconds`` between retries, stopping early with ``Cancelled`` when cancelled."""
    _sleep(seconds, cancel)


def usable_retry_after(exc: BaseException) -> float | None:
    """The server's wait carried by ``exc``, capped, or None when it is absent or broken.

    The constructor of ``HTTPStatusError`` already checks it, but a wrapper or a subclass can set
    the attribute later: NaN, infinity, a negative number or text must mean the normal backoff
    (#1853), never a crash or a wait of no time at all.
    """
    raw = getattr(exc, "retry_after", None)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        seconds = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, RETRY_AFTER_MAX)


def retry_delay(
    base: float, attempt: int = 1, *, rand: Callable[[], float] = random.random
) -> float:
    """Exponential backoff for ``attempt`` with bounded jitter, capped."""
    delay = min(base * (2 ** max(0, attempt - 1)), MAX_BACKOFF)
    return min(delay * (1.0 + BACKOFF_JITTER * rand()), MAX_BACKOFF)


class RedirectRefused(DownloadError):
    """A redirect the policy refuses (insecure, unparsable or not on the allow-list).

    Asking again gets the same redirect and the same answer, so retry loops fail at once
    instead of waiting out their backoff (2026-11-27).
    """


def check_redirect(
    current: str,
    location: str,
    *,
    origin: tuple[str, str, int],
    redirect_allowed: Callable[[str], bool] | None,
) -> tuple[str, bool]:
    """The one redirect policy of both HTTP stacks (#2322 architecture 6).

    Returns ``(target, keep_credentials)``: the absolute target, and whether it is still
    on ``origin`` (the first URL's scheme, host and port), so credential headers may go
    with it. Raises :class:`RedirectRefused` for an unparsable target, a fall back to
    http after https (on this hop or since the first URL), or a target ``redirect_allowed``
    refuses.
    """
    target = urllib.parse.urljoin(current, location)
    try:
        tscheme, thost, tport, _ = _split_url(target)
        cscheme = _split_url(current)[0]
    except DownloadError as exc:
        # The target, not the raw Location: a relative Location has no scheme, so
        # public_text cannot strip a key or login it carries (#1853).
        raise RedirectRefused(f"refusing redirect from {current} to {target!r}: {exc}") from exc
    if tscheme != "https" and "https" in (origin[0], cscheme):
        raise RedirectRefused(f"refusing insecure redirect from {current} to {target}")
    if redirect_allowed is not None and not redirect_allowed(target):
        raise RedirectRefused(f"redirect to disallowed URL: {target}")
    return target, (tscheme, thost, tport) == tuple(origin)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """A redirect handler that never leaks credentials or downgrades to http.

    ``urllib``'s stock handler copies every non-content header — including
    ``Authorization`` and ``Cookie`` — onto the redirect target regardless of
    origin, and follows ``https``→``http``.  This subclass drops credentials
    whenever the origin changes, refuses an insecure downgrade, and consults an
    optional per-hop ``redirect_allowed`` allow-list callback. The policy is
    :func:`check_redirect`, shared with :class:`HttpClientPool`.
    """

    def __init__(self, redirect_allowed: Callable[[str], bool] | None = None) -> None:
        super().__init__()
        self._redirect_allowed = redirect_allowed

    @staticmethod
    def _refuse(fp: Any, message: str) -> NoReturn:
        """Drain and close the abandoned response, then refuse the redirect.

        ``redirect_request`` runs before ``urllib``'s ``http_error_302`` reaches
        its own ``fp.read(); fp.close()``, so raising here would leak the
        response socket (N4). ``fp`` is ``None`` in direct unit-test calls.
        """
        if fp is not None:
            with contextlib.closing(fp):
                with contextlib.suppress(Exception):
                    fp.read(REDIRECT_DRAIN_BYTES)  # bounded: the body is untrusted
        raise RedirectRefused(message)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            if not hasattr(req, "_nadare_origin"):
                # The first URL of the chain; later requests inherit it below.
                req._nadare_origin = _split_url(req.full_url)[:3]
            _target, keep = check_redirect(
                req.full_url,
                newurl,
                origin=req._nadare_origin,
                redirect_allowed=self._redirect_allowed,
            )
        except DownloadError as exc:  # RedirectRefused, or an unparsable request URL
            self._refuse(fp, str(exc))
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new._nadare_origin = req._nadare_origin
            # urllib copies the previous headers. Keep explicit service agents such as STOVE.
            if new.get_header("User-agent") in (USER_AGENT, GENERIC_USER_AGENT):
                new.add_header("User-Agent", user_agent(new.full_url))
            if not keep:
                for header in [h for h in new.headers if h.lower() in CREDENTIAL_HEADERS]:
                    del new.headers[header]
        return new


def _make_tracked_connection(
    base: type[http.client.HTTPConnection], state: dict[str, bool]
) -> type[http.client.HTTPConnection]:
    """Connection subclass that marks ``state['sent']`` only after connect/TLS completes."""

    class _TrackedConnection(base):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._create_connection = _dial  # Stop can end the connect (#1918)

        def _tunnel(self) -> Any:
            # The proxy's CONNECT goes through send() too, but it is not the request: a
            # refusal here (or a TLS failure after it) is still before send (#1853).
            self._nadare_tunneling = True
            try:
                return super()._tunnel()
            finally:
                self._nadare_tunneling = False

        def send(self, data: Any) -> None:
            if self.sock is None:
                if self.auto_open:
                    self.connect()
                else:
                    raise http.client.NotConnected()
            if not getattr(self, "_nadare_tunneling", False):
                state["sent"] = True
            super().send(data)

    return _TrackedConnection


class _TrackedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, state: dict[str, bool]) -> None:
        super().__init__()
        self._state = state
        self._conn_cls = _make_tracked_connection(http.client.HTTPConnection, state)

    def http_open(self, req: urllib.request.Request) -> Any:
        self._state["tracked"] = True
        return self.do_open(self._conn_cls, req)


class _TrackedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, state: dict[str, bool], *, context: Any) -> None:
        super().__init__(context=context)
        self._state = state
        self._conn_cls = _make_tracked_connection(http.client.HTTPSConnection, state)

    def https_open(self, req: urllib.request.Request) -> Any:
        self._state["tracked"] = True
        return self.do_open(
            self._conn_cls, req, context=self._context
        )


def _build_opener(redirect_allowed: Callable[[str], bool] | None) -> Any:
    """An opener with the safe redirect guard and Nadare's pinned CA context."""
    guard = _SafeRedirectHandler(redirect_allowed)
    state = {"tracked": False, "sent": False}
    https_handler = _TrackedHTTPSHandler(state, context=tls.ssl_context())
    http_handler = _TrackedHTTPHandler(state)
    try:
        opener = urllib.request.build_opener(guard, https_handler, http_handler)
    except TypeError as exc:  # a one- or two-handler stub in older tests
        if "argument" not in str(exc):
            raise
        try:
            opener = urllib.request.build_opener(guard, https_handler)
        except TypeError as inner:
            if "argument" not in str(inner):
                raise
            opener = urllib.request.build_opener(guard)
    with contextlib.suppress(AttributeError):
        opener._nadare_send_state = state
    return opener


_URL_IN_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")


def public_text(text: str) -> str:
    """``text`` with every URL in it reduced to :func:`public_url` (no query, fragment, login)."""
    return _URL_IN_TEXT_RE.sub(lambda match: public_url(match.group(0)), text)


def public_url(url: str) -> str:
    """``url`` as it may be logged or shown: scheme, host and path only.

    A publisher URL carries keys and passwords in its query string, and the final error
    text of a failed fetch ends up in the run log and the error dialog.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:  # a malformed IPv6 bracket
        return "<invalid url>"
    host = parts.netloc.rpartition("@")[2]
    if not host:
        return parts.path or "<invalid url>"
    if not parts.scheme:
        return f"{host}{parts.path}"
    return f"{parts.scheme}://{host}{parts.path}"


def scrub_exception(exc: BaseException) -> BaseException:
    """Scrub URL secrets from ``exc`` and every chained cause/context in place (#1853)."""
    seen: set[int] = set()
    stack: list[BaseException | None] = [exc]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        stack.append(cur.__cause__)
        stack.append(cur.__context__)
        if isinstance(cur, urllib.error.HTTPError):
            if isinstance(getattr(cur, "url", None), str):
                cur.url = public_url(cur.url)
            if isinstance(getattr(cur, "filename", None), str):
                cur.filename = public_url(cur.filename)
            if isinstance(getattr(cur, "msg", None), str):
                cur.msg = public_text(cur.msg)
        elif isinstance(cur, urllib.error.URLError):
            if isinstance(cur.reason, BaseException):
                stack.append(cur.reason)
            elif isinstance(cur.reason, str):
                cur.reason = public_text(cur.reason)
        if isinstance(cur, OSError):
            if isinstance(cur.strerror, str):
                cur.strerror = public_text(cur.strerror)
            if isinstance(cur.filename, str):
                cur.filename = public_text(cur.filename)
            if isinstance(cur.filename2, str):
                cur.filename2 = public_text(cur.filename2)
        if cur.args:
            cur.args = tuple(public_text(a) if isinstance(a, str) else a for a in cur.args)
    return exc


def http_open(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    redirect_allowed: Callable[[str], bool] | None = None,
    data: bytes | None = None,
) -> Any:
    """Open a URL, translating HTTP/URL errors into :class:`DownloadError`.

    Without ``data`` the request is a GET; with it, a POST carrying that body.
    Redirects go through :class:`_SafeRedirectHandler`, so credentials never
    follow a cross-origin hop, ``https``→``http`` is refused, and a supplied
    ``redirect_allowed`` allow-list is enforced per hop.
    """
    pause_for_host(url, _DIAL_CANCEL.get())
    opener = _build_opener(redirect_allowed)
    send_state = getattr(opener, "_nadare_send_state", None)
    try:
        response = opener.open(_request(url, headers, data), timeout=timeout)  # noqa: S310
        final_url = getattr(response, "geturl", lambda: url)()
        return transfer.Response(response, final_url)
    except DownloadError:
        raise
    except urllib.error.HTTPError as exc:
        err = HTTPStatusError(
            f"HTTP {exc.code} for {public_url(url)}",
            status=exc.code,
            retry_after=parse_retry_after(
                exc.headers.get("Retry-After") if exc.headers else None
            ),
            url=url,
            headers=dict(exc.headers.items()) if exc.headers else None,
        )
        err.before_send = False
        raise err from scrub_exception(exc)
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        # HTTPException: the other side did not speak HTTP (a SOCKS proxy, a captive portal).
        err = DownloadError(f"cannot reach {public_url(url)}: {exc}{_proxy_hint(url)}")
        if isinstance(send_state, dict) and send_state.get("tracked"):
            err.before_send = not send_state["sent"]
        raise err from scrub_exception(exc)


def _pool_can_serve(url: str) -> bool:
    """False when the environment routes ``url`` through a proxy the pool cannot use.

    The pool speaks to ``http://`` proxies only. For any other proxy it would silently go
    straight to the origin, so those downloads keep the urllib path.
    """
    scheme, host = urllib.parse.urlparse(url).scheme, urllib.parse.urlparse(url).hostname or ""
    return not _proxy_configured(scheme, host) or _proxy_for(scheme, host) is not None


def _open_pooled(
    pool: HttpClientPool,
    url: str,
    *,
    headers: Mapping[str, str] | None,
    timeout: int,
    redirect_allowed: Callable[[str], bool] | None,
) -> HttpResponse:
    """:func:`http_open` over a keep-alive pool: same errors, same 2xx-only rule."""
    try:
        response = pool.open(
            url,
            headers=headers,
            timeout=timeout,
            redirects=10,  # what urllib follows
            redirect_allowed=redirect_allowed,
            strict_proxy=True,
        )
    except DownloadError:
        raise
    except (http.client.HTTPException, OSError, ValueError) as exc:
        raise DownloadError(f"cannot reach {url}: {exc}") from scrub_exception(exc)
    if not 200 <= response.status < 300:
        # Read a small declared error body so the connection can serve the next file. Anything
        # else is not read (it could block until the timeout); closing then drops the connection.
        length = response.header("Content-Length")
        if length and length.isdigit() and int(length) <= REDIRECT_DRAIN_BYTES:
            with contextlib.suppress(Exception):
                response.read(int(length))
        response.close()
        raise HTTPStatusError(
            f"HTTP {response.status} for {url}",
            status=response.status,
            retry_after=parse_retry_after(response.header("Retry-After")),
            url=url,
        )
    return response


#: How often a read waiting for body bytes looks at the cancel token (seconds).
_CANCEL_POLL = 0.05


def _response_socket(response: Any) -> Any:
    """The socket under a urllib or pooled response, when it can be found.

    A pooled response is wrapped twice (the transfer meter, then :class:`HttpResponse`);
    the ``http.client`` response inside holds the socket (#1854).
    """
    for _ in range(4):
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if hasattr(sock, "shutdown"):
            return sock
        try:
            response = object.__getattribute__(response, "_response")
        except AttributeError:
            return None
    return None


#: How long one address may stay pending before the next one is dialled beside it (#2007).
#: RFC 8305 gives the first family a short head start, so a healthy IPv6 handshake on a long
#: path is not lost to a slow IPv4 answer, while a dropped family costs a quarter second.
HAPPY_EYEBALLS_DELAY = 0.25
#: The longest one connect may take, whatever the caller's (read) timeout (#2216). A server
#: that has not answered a SYN by then is not going to; the retry gets another address.
CONNECT_TIMEOUT = 15.0
#: Seconds an address that never answered a connect is dialled after every other one (#2216).
DEAD_ADDRESS_TTL = 300.0
#: Extra lookups made when every address of a name is one that never answered (#2216): the
#: publisher's DNS (HoYo's spreads hosts over several CDNs, TTL 15-60 s) may name another.
RELOOKUPS = 3
#: (address, port) -> monotonic time until which it counts as dead (#2216).
_DEAD_ADDRESSES: dict[tuple[str, int], float] = {}
_DEAD_LOCK = threading.Lock()
#: ``connect_ex`` codes that mean "still in flight", not "this address cannot work".
_CONNECT_PENDING = frozenset({errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY})


def _interleaved_addresses(infos: list[Any]) -> list[Any]:
    """Resolver answers ordered so the address families alternate (#2007).

    The family of the first answer keeps the first slot (the resolver ranked it best), and
    every later slot takes the other family in turn: v6, v4, v6, v4. Within a family the
    resolver's order is kept.
    """
    families: list[int] = []
    for info in infos:
        if info[0] not in families:
            families.append(info[0])
    if len(families) < 2:
        return list(infos)
    by_family = {family: [info for info in infos if info[0] == family] for family in families}
    ordered: list[Any] = []
    while any(by_family.values()):
        for family in families:
            if by_family[family]:
                ordered.append(by_family[family].pop(0))
    return ordered


def _dead_addresses() -> set[tuple[str, int]]:
    """The addresses that never answered a connect and are still remembered (#2216)."""
    now = time.monotonic()
    with _DEAD_LOCK:
        for key in [key for key, until in _DEAD_ADDRESSES.items() if until <= now]:
            del _DEAD_ADDRESSES[key]
        return set(_DEAD_ADDRESSES)


def _mark_dead(targets: list[Any]) -> None:
    until = time.monotonic() + DEAD_ADDRESS_TTL
    with _DEAD_LOCK:
        for target in targets:
            _DEAD_ADDRESSES[(target[0], target[1])] = until


def _mark_alive(target: Any) -> None:
    with _DEAD_LOCK:
        _DEAD_ADDRESSES.pop((target[0], target[1]), None)


def _resolve(host: str, port: int, cancel: Cancel | None) -> list[Any]:
    """The addresses to dial for ``host``, those that never answered last (#2216).

    When every address of an answer is one that never answered, the name is looked up again,
    up to :data:`RELOOKUPS` times, because the publisher's DNS may name a reachable CDN on
    the next answer. The known-dead addresses are still dialled, after the rest: the route
    may have come back.
    """
    infos = _interleaved_addresses(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
    dead = _dead_addresses()
    if not dead:
        return infos

    def is_dead(info: Any) -> bool:
        return (info[4][0], info[4][1]) in dead

    for _ in range(RELOOKUPS):
        if not infos or not all(is_dead(info) for info in infos):
            break
        _check_cancel(cancel)
        fresh = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        known = {info[4] for info in infos}
        infos += [info for info in _interleaved_addresses(fresh) if info[4] not in known]
    return sorted(infos, key=is_dead)  # stable: the resolver's order is kept otherwise


def _happy_connect(
    address: tuple[str, int],
    limit: float | None,
    source_address: Any,
    cancel: Cancel | None,
) -> socket.socket:
    """Connect to ``address``, dialling its addresses side by side (#2007).

    A name that announces IPv6 while the network drops it used to cost every new connection
    the whole timeout before IPv4 was tried: range workers and store calls sat there. The
    first answer is dialled at once; while it is still pending the next one follows
    :data:`HAPPY_EYEBALLS_DELAY` later, then the next, across both families. The first socket
    that connects is returned, with ``limit`` as its timeout, and the others are closed. The
    whole call is bounded by ``limit``, and by :data:`CONNECT_TIMEOUT` (#2216), and raises
    ``TimeoutError`` at its end; the addresses still pending then are remembered as dead, and
    :func:`_resolve` puts them last next time (or looks the name up again). Stop
    (:data:`_CANCEL_POLL`) ends the wait too (#1918). Non-blocking sockets plus ``select``
    keep a pending connect at one fd and no thread. A name lookup itself still runs to the
    resolver's own timeout.
    """
    import select

    _check_cancel(cancel)
    host, port = address
    infos = _resolve(host, port, cancel)
    if not infos:
        raise OSError(f"getaddrinfo returned nothing for {host}")
    connect_limit = CONNECT_TIMEOUT if limit is None else min(limit, CONNECT_TIMEOUT)
    deadline = time.monotonic() + connect_limit
    pending: list[socket.socket] = []
    targets: dict[socket.socket, Any] = {}
    last: BaseException | None = None
    index = 0
    next_start = 0.0
    try:
        while True:
            _check_cancel(cancel)
            now = time.monotonic()
            while index < len(infos) and (not pending or now >= next_start):
                family, kind, proto, _name, target = infos[index]
                index += 1
                sock: socket.socket | None = None
                try:
                    sock = socket.socket(family, kind, proto)
                    if source_address:
                        sock.bind(source_address)
                    sock.setblocking(False)
                    code = sock.connect_ex(target)
                except OSError as exc:
                    # An address this machine cannot even set up (IPv6 switched off, a bind
                    # that the kernel refuses) must not end the connect: try the next one.
                    if sock is not None:
                        sock.close()
                    last = exc
                    continue
                if code == 0:
                    _mark_alive(target)
                    sock.settimeout(limit)
                    return sock
                if code not in _CONNECT_PENDING:
                    sock.close()
                    last = OSError(code, os.strerror(code))
                    continue
                pending.append(sock)
                targets[sock] = target
                next_start = time.monotonic() + HAPPY_EYEBALLS_DELAY
            if not pending:
                if index >= len(infos):
                    if last is not None:
                        raise last
                    raise OSError(f"no address of {host} could be dialled")
                continue
            wait = _CANCEL_POLL
            if index < len(infos):
                wait = min(wait, max(0.0, next_start - time.monotonic()))
            left = deadline - time.monotonic()
            if left <= 0:
                unanswered = [targets[sock] for sock in pending]
                _mark_dead(unanswered)
                raise _ConnectTimeout(tuple(dict.fromkeys(str(t[0]) for t in unanswered)))
            wait = min(wait, left)
            # poll, not select: Nadare raises its own file limit (fdlimit), and select()
            # refuses a descriptor numbered 1024 or higher.
            poller = select.poll()
            for item in pending:
                poller.register(item, select.POLLOUT)
            done = {fd for fd, _mask in poller.poll(wait * 1000)}
            for sock in [item for item in pending if item.fileno() in done]:
                code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                pending.remove(sock)
                if code == 0:
                    _mark_alive(targets[sock])
                    sock.settimeout(limit)
                    return sock
                sock.close()
                last = OSError(code, os.strerror(code))
    finally:
        for sock in pending:
            sock.close()


def _cancellable_connect(cancel: Cancel) -> Callable[..., socket.socket]:
    """A ``socket.create_connection`` that Stop can end while it is still connecting (#1918).

    The dialling is :func:`_happy_connect`, so a token is watched and the host's addresses are
    tried side by side (#2007). The socket handed back is a normal one with the caller's
    timeout.
    """

    def connect(
        address: tuple[str, int],
        timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
        source_address: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> socket.socket:
        limit = None if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout  # type: ignore[attr-defined]
        return _happy_connect(address, limit, source_address, cancel)

    return connect


#: The Stop token the current connect watches (#1918). Set by :func:`_watch_connect` around
#: an open, read by :func:`_dial`; a context variable so no opener or pool signature (or test
#: stand-in for one) has to carry it, and each range worker thread sets its own.
_DIAL_CANCEL: contextvars.ContextVar[Cancel | None] = contextvars.ContextVar(
    "nadare_dial_cancel", default=None
)


@contextlib.contextmanager
def _watch_connect(cancel: Cancel | None) -> Iterator[None]:
    """Let Stop end any connect made inside this block (#1918)."""
    if cancel is None:
        yield
        return
    mark = _DIAL_CANCEL.set(cancel)
    try:
        yield
    finally:
        _DIAL_CANCEL.reset(mark)


def _dial(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
    source_address: Any = None,
    *args: Any,
    **kwargs: Any,
) -> socket.socket:
    """The ``_create_connection`` of Nadare's connections (#1918, #2007).

    One implementation with and without a Stop token: every address of the host is dialled
    side by side, so a dropped family no longer costs the caller its whole timeout.
    """
    cancel = _DIAL_CANCEL.get()
    limit = None if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout  # type: ignore[attr-defined]
    try:
        return _happy_connect(address, limit, source_address, cancel)
    except ServerNotResponding:
        raise
    except TimeoutError as exc:  # the connect itself timed out: say which host (#1919, #2216)
        raise ServerNotResponding(str(address[0]), getattr(exc, "addresses", ())) from exc


@contextlib.contextmanager
def _stop_shuts_the_socket(sock: Any, cancel: Cancel | None) -> Iterator[None]:
    """Let Stop end a read that is blocked on the network.

    A blocked read cannot be interrupted from the thread that is inside it: a stalled or
    slow-dripping response holds it until the socket timeout. A tiny watcher shuts the
    socket down as soon as Stop is pressed, so the read returns at once and the caller
    turns that into ``Cancelled``.
    """
    if sock is None or cancel is None:
        yield
        return
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(_CANCEL_POLL):
            if cancel.cancelled:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                return

    watcher = threading.Thread(target=watch, name="nadare-fetch-stop", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stop.set()
        watcher.join(timeout=1.0)


def _read_body(response: Any, amount: int, cancel: Cancel | None) -> bytes:
    """Read up to ``amount`` bytes, ending at once when Stop is pressed.

    With a token the body is read in blocks that check it, and the socket watcher ends a
    block that is still waiting for bytes.
    """
    if cancel is None:
        return response.read(amount)
    blocks: list[bytes] = []
    total = 0
    with _stop_shuts_the_socket(_response_socket(response), cancel):
        while total < amount:
            cancel.raise_if_cancelled()
            try:
                block = response.read(min(65536, amount - total))
            except (OSError, ValueError, http.client.HTTPException):
                # Stop shut the socket: TLS can report that as ValueError ("Read on
                # closed or unwrapped SSL socket") as well as OSError.
                if cancel.cancelled:
                    raise _cancelled() from None
                raise
            if not block:
                break
            blocks.append(block)
            total += len(block)
    cancel.raise_if_cancelled()  # a Stop during the last block is not a short body
    return b"".join(blocks)


def _read_bounded(
    resp: Any, url: str, max_bytes: int, cancel: Cancel | None
) -> bytes:
    """Read a bounded HTTP body, turning early EOF or short Content-Length into DownloadError."""
    if cancel is not None and hasattr(resp, "cancel"):
        resp.cancel = cancel
    try:
        data = _read_body(resp, max_bytes + 1, cancel)
    except http.client.IncompleteRead as exc:
        if cancel is not None and cancel.cancelled:
            raise _cancelled() from None
        err = DownloadError(f"incomplete response for {public_url(url)}: {exc}")
        err.before_send = False
        raise err from scrub_exception(exc)
    if len(data) > max_bytes:
        raise DownloadError(
            f"response too large (over {max_bytes} bytes) for {public_url(url)}"
        )
    expected = transfer._declared_length(resp)
    if expected is not None and len(data) < expected:
        short = http.client.IncompleteRead(data, expected - len(data))
        err = DownloadError(
            f"incomplete response for {public_url(url)}: {len(data)} of {expected} bytes"
        )
        err.before_send = False
        raise err from short
    return data


def http_get(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    redirect_allowed: Callable[[str], bool] | None = None,
    max_bytes: int = MAX_TEXT_BYTES,
    cancel: Cancel | None = None,
) -> bytes:
    _check_cancel(cancel)  # an already-stopped call opens no connection
    with _watch_connect(cancel), http_open(
        url, headers=headers, timeout=timeout, redirect_allowed=redirect_allowed
    ) as resp:
        return _read_bounded(resp, url, max_bytes, cancel)


def http_post(
    url: str,
    body: bytes,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    redirect_allowed: Callable[[str], bool] | None = None,
    max_bytes: int = MAX_TEXT_BYTES,
    cancel: Cancel | None = None,
) -> bytes:
    """POST ``body`` and return the reply, with the same bounds and Stop as :func:`http_get`."""
    _check_cancel(cancel)  # an already-stopped call opens no connection
    with _watch_connect(cancel), http_open(
        url,
        headers=headers,
        timeout=timeout,
        redirect_allowed=redirect_allowed,
        data=body,
    ) as resp:
        return _read_bounded(resp, url, max_bytes, cancel)


def http_range(
    url: str,
    start: int,
    end: int,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    redirect_allowed: Callable[[str], bool] | None = None,
    cancel: Cancel | None = None,
) -> tuple[bytes, int]:
    """Fetch inclusive bytes ``start..end`` via HTTP Range; return ``(data, total_size)`` (#2131).

    Refuses any status other than ``206 Partial Content`` or a mismatched ``Content-Range``
    before reading the body, so a server that ignores ``Range`` never transfers the full object.
    """
    if start < 0 or end < start:
        raise ValueError(f"invalid byte range: {start}-{end}")
    _check_cancel(cancel)
    req_headers = dict(headers or {})
    req_headers["Range"] = f"bytes={start}-{end}"
    expected = end - start + 1
    with _watch_connect(cancel), http_open(
        url, headers=req_headers, timeout=timeout, redirect_allowed=redirect_allowed
    ) as resp:
        status = getattr(resp, "status", None)
        if status != 206:
            raise DownloadError(
                f"server did not honour Range (HTTP {status}) for {public_url(url)}"
            )
        parsed = _parse_content_range(resp.headers.get("Content-Range", ""))
        if parsed is None or parsed[0] != start or parsed[1] != end or parsed[2] <= end:
            raise DownloadError(f"malformed Content-Range for {public_url(url)}")
        data = _read_bounded(resp, url, expected, cancel)
        if len(data) != expected:
            raise DownloadError(
                f"incomplete range response for {public_url(url)}: {len(data)} of {expected} bytes"
            )
        return data, parsed[2]


def fetch_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    redirect_allowed: Callable[[str], bool] | None = None,
    cancel: Cancel | None = None,
) -> Any:
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    return json.loads(
        http_get(
            url,
            headers=hdrs,
            timeout=timeout,
            redirect_allowed=redirect_allowed,
            cancel=cancel,
        ).decode("utf-8")
    )


@dataclass(frozen=True)
class JsonResponse:
    """Parsed JSON along with HTTP status and ETag (for conditional GETs, #2329)."""

    status: int
    data: Any
    etag: str = ""


def fetch_json_conditional(
    url: str,
    *,
    etag: str = "",
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    redirect_allowed: Callable[[str], bool] | None = None,
    max_bytes: int = MAX_TEXT_BYTES,
) -> JsonResponse:
    """Fetch JSON with optional ``If-None-Match``; returns status 304 on Not Modified."""
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    if etag:
        hdrs["If-None-Match"] = etag
    try:
        with http_open(
            url, headers=hdrs, timeout=timeout, redirect_allowed=redirect_allowed
        ) as resp:
            raw = _read_bounded(resp, url, max_bytes, None)
            resp_etag = (resp.headers.get("ETag") or "").strip() if resp.headers else ""
            status = int(getattr(resp, "status", 200) or 200)
            return JsonResponse(
                status=status, data=json.loads(raw.decode("utf-8")), etag=resp_etag
            )
    except HTTPStatusError as exc:
        if exc.status == 304:
            return JsonResponse(status=304, data=None, etag=exc.headers.get("etag", etag))
        raise


# ---------------------------------------------------------------------------
# hashing / verification
# ---------------------------------------------------------------------------
class _Crc32Hasher:
    __slots__ = ("_value",)

    def __init__(self) -> None:
        self._value = 0

    def update(self, data: bytes) -> None:
        self._value = zlib.crc32(data, self._value)

    def hexdigest(self) -> str:
        return f"{self._value & 0xFFFFFFFF:08X}"


class _Crc64Hasher:
    __slots__ = ("_inner",)

    def __init__(self) -> None:
        self._inner = crc64.Crc64()

    def update(self, data: bytes) -> None:
        self._inner.update(data)

    def hexdigest(self) -> str:
        return f"{self._inner.value:016x}"


def _new_hasher(name: str) -> Any:
    if name == "crc32":
        return _Crc32Hasher()
    if name == "crc64":
        return _Crc64Hasher()
    return hashlib.new(name)


def _check_expected_digests(
    digests: Mapping[str, str],
    name: str,
    *,
    expected_sha256: str | None = None,
    expected_sha512: str | None = None,
    expected_md5: str | None = None,
    expected_crc32: str | None = None,
    expected_crc64: int | None = None,
) -> str | None:
    """Return an error message when any expected digest mismatches, else ``None``."""
    if expected_sha256 and digests.get("sha256", "").lower() != expected_sha256.lower():
        return f"sha256 mismatch for {name}"
    if expected_sha512 and digests.get("sha512", "").lower() != expected_sha512.lower():
        return f"sha512 mismatch for {name}"
    if expected_md5 and digests.get("md5", "").lower() != expected_md5.lower():
        return f"md5 mismatch for {name}"
    if expected_crc32 and digests.get("crc32", "").upper() != expected_crc32.upper():
        return f"crc32 mismatch for {name}"
    if expected_crc64 is not None:
        actual = digests.get("crc64", "")
        if not actual or int(actual, 16) != expected_crc64:
            return f"crc64 mismatch for {name}"
    return None


def hash_file(
    path: str | os.PathLike[str],
    algorithms: tuple[str, ...] = ("sha256",),
    *,
    chunk: int = DEFAULT_CHUNK,
    cancel: Cancel | None = None,
) -> dict[str, str]:
    """Stream ``path`` once, returning ``{algorithm: hexdigest}``.

    With ``cancel``, a large file stops between blocks (#1469): hashing a resumed archive can
    take minutes."""
    hashers = {name: _new_hasher(name) for name in algorithms}
    with open(path, "rb") as fh:
        while True:
            _check_cancel(cancel)
            block = fh.read(chunk)
            if not block:
                break
            for hasher in hashers.values():
                hasher.update(block)
    return {name: h.hexdigest() for name, h in hashers.items()}


def regular_file_md5(path: Path, cancel: Cancel | None) -> str | None:
    """md5 of a regular file (no link followed), or ``None`` when it is not one."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        digest = hashlib.md5()  # noqa: S324 - the publisher's own object hash, not a signature
        while block := handle.read(DEFAULT_CHUNK):
            if cancel is not None:
                cancel.raise_if_cancelled()
            digest.update(block)
    return digest.hexdigest()


def installer_sha256(value: str) -> str | None:
    """Return a canonical installer checksum only when all 64 hex digits are present."""
    text = str(value or "").strip().lower()
    return text if re.fullmatch(r"[0-9a-f]{64}", text) else None


def sha256_file(path: Path, *, cancel: Cancel | None = None) -> str:
    """Stream a file through the common cancellable hasher."""
    return hash_file(path, cancel=cancel)["sha256"]


def verify_file(
    path: str | os.PathLike[str],
    *,
    sha256: str | None = None,
    sha512: str | None = None,
    size: int | None = None,
    cancel: Cancel | None = None,
) -> bool:
    """Compare a file against any provided size/hash. Missing file -> False."""
    p = Path(path)
    if not p.is_file():
        return False
    if size is not None and p.stat().st_size != size:
        return False
    wanted = [a for a, v in (("sha256", sha256), ("sha512", sha512)) if v]
    if not wanted:
        return True
    digests = hash_file(p, tuple(wanted), cancel=cancel)
    if sha256 and digests["sha256"].lower() != sha256.lower():
        return False
    if sha512 and digests["sha512"].lower() != sha512.lower():
        return False
    return True


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------
_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", re.IGNORECASE)


def _parse_content_range(value: str) -> tuple[int, int, int] | None:
    """``bytes 100-199/1000`` -> ``(100, 199, 1000)`` (total may be ``*`` -> -1)."""
    match = _CONTENT_RANGE_RE.match(value or "")
    if not match:
        return None
    try:
        first, last = int(match[1]), int(match[2])
        total = -1 if match[3] == "*" else int(match[3])
    except ValueError:
        return None
    if first > last or (total != -1 and last >= total):
        return None
    return first, last, total


def _drop_symlinked_part(part: Path) -> None:
    """Remove a symlink planted at the ``.part`` path before it is opened.

    ``open(part, "wb")``/``"ab"`` follows a symlink, so a link left at the
    staged path would make the download write *through* it and clobber its
    target (the class of escape ``_refuse_symlinked_parent`` guards against for
    directories). ``unlink`` removes the link, never its target, so the
    download then proceeds into a real file at ``part``.
    """
    if part.is_symlink():
        part.unlink()


_PART_FLAGS = {
    "wb": os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
    "ab": os.O_WRONLY | os.O_CREAT | os.O_APPEND,
    "r+b": os.O_RDWR,
    "rb": os.O_RDONLY,
}


def _open_part(part: Path, mode: str) -> BinaryIO:
    """``open(part, mode)`` that never follows a link at ``part`` (audit 11-30 P01 F7, #2015).

    ``_drop_symlinked_part`` removes a link found before the open; one planted after that check
    makes this open fail with ELOOP instead of writing through it.
    """
    fd = os.open(part, _PART_FLAGS[mode] | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        return os.fdopen(fd, mode)
    except BaseException:
        os.close(fd)
        raise


def _emit_progress(emit: Emitter, stage: str, done: int, total: int) -> None:
    measurement = transfer.current_transfer()
    connections = measurement.active if measurement is not None else 0
    progress = (done / total) if total > 0 else None
    sizes = f"{human_size(done)} / {human_size(total)}" if total > 0 else human_size(done)
    data: dict[str, Any] = {
        "stage": stage,
        "done": done,
        "total": total,
        "connections": connections,
    }
    endpoint = measurement.last_endpoint if measurement is not None else None
    if endpoint is not None:
        data["host"] = endpoint[0]
        data["port"] = endpoint[1]
    emit(
        Event(
            "progress",
            f"{stage}: {sizes}",
            progress=progress,
            data=data,
        )
    )


class _BeforeWriteRefused(BaseException):
    """Sentinel carrying an exception raised by a ``before_write`` guard past retry loops."""

    def __init__(self, inner: BaseException) -> None:
        self.inner = inner


def _run_before_write(before_write: Callable[[Path], None] | None, target: Path) -> None:
    if before_write is not None:
        try:
            before_write(target)
        except BaseException as exc:
            raise _BeforeWriteRefused(exc) from None


def _open_stream(
    url: str,
    *,
    headers: Mapping[str, str],
    timeout: int,
    redirect_allowed: Callable[[str], bool] | None,
    pool: HttpClientPool | None,
) -> Any:
    """Open ``url`` via ``pool`` when supported, else :func:`http_open` (shared HTTP path)."""
    extra: dict[str, Any] = {}
    if redirect_allowed is not None:
        extra["redirect_allowed"] = redirect_allowed
    if pool is None or not _pool_can_serve(url):
        return http_open(url, headers=headers, timeout=timeout, **extra)
    try:
        return _open_pooled(
            pool,
            url,
            headers=headers,
            timeout=timeout,
            redirect_allowed=redirect_allowed,
        )
    except ProxyNotSupported:
        # A redirect reached a scheme whose proxy the pool cannot use: urllib can.
        return http_open(url, headers=headers, timeout=timeout, **extra)


def _download_once(
    url: str,
    part: Path,
    *,
    headers: Mapping[str, str] | None,
    timeout: int,
    resume: bool,
    emit: Emitter,
    cancel: Cancel | None,
    chunk: int,
    expected_size: int | None = None,
    redirect_allowed: Callable[[str], bool] | None = None,
    pool: HttpClientPool | None = None,
    digests_out: dict[str, str] | None = None,
    hash_algorithms: tuple[str, ...] = ("sha256", "sha512", "md5"),
    before_write: Callable[[Path], None] | None = None,
) -> bool:
    """One attempt. Returns True if the server resumed, False if it restarted."""
    _run_before_write(before_write, part)
    _drop_symlinked_part(part)
    offset = part.stat().st_size if (resume and part.exists()) else 0
    req_headers = dict(headers or {})
    if offset:
        req_headers.setdefault("Range", f"bytes={offset}-")

    limit = expected_size if expected_size is not None else MAX_DOWNLOAD_BYTES

    def open_url() -> Any:
        return _open_stream(
            url,
            headers=req_headers,
            timeout=timeout,
            redirect_allowed=redirect_allowed,
            pool=pool,
        )

    try:
        with _watch_connect(cancel):
            resp_cm = open_url()
    except DownloadError as exc:
        if not (offset and "HTTP 416" in str(exc)):
            raise
        # The part file is already as long as the file (or unusable): resuming
        # can never succeed, so drop it and fetch the file from the start.
        part.unlink(missing_ok=True)
        offset = 0
        req_headers.pop("Range", None)
        with _watch_connect(cancel):
            resp_cm = open_url()

    with resp_cm as resp:
        if isinstance(resp, transfer.Response):
            resp.cancel = cancel
        status = getattr(resp, "status", None) or resp.getcode()
        # Missing Content-Length means "unknown", not zero: don't reject the body.
        length = resp.headers.get("Content-Length")
        total = int(length) if length else -1
        if status == 206 and offset:
            parsed = _parse_content_range(resp.headers.get("Content-Range", ""))
            if parsed is None:
                raise DownloadError(f"malformed Content-Range for {url}")
            start, _end, total = parsed
            if start != offset:
                raise DownloadError(f"server resumed at {start}, expected {offset}")
            mode, done, resumed = "ab", offset, True
        elif status == 206:
            # We sent no Range, so a partial body is a fragment, not the file.
            raise DownloadError(f"unexpected 206 Partial Content for {url}")
        else:
            # No resume support (200): start over from zero.
            offset, mode, done, resumed = 0, "wb", 0, False
        if total > limit:
            raise IntegrityError(f"download larger than expected: {total} > {limit} bytes")

        _run_before_write(before_write, part)
        part.parent.mkdir(parents=True, exist_ok=True)
        hashers = (
            {alg: _new_hasher(alg) for alg in hash_algorithms}
            if digests_out is not None and not resumed
            else None
        )
        with _open_part(part, mode) as fh, _stop_shuts_the_socket(_response_socket(resp), cancel):
            while True:
                if cancel is not None and cancel.cancelled:
                    raise _cancelled()
                try:
                    block = resp.read(chunk)
                except (OSError, ValueError):
                    # The Stop watcher shut the socket (TLS may say ValueError).
                    if cancel is not None and cancel.cancelled:
                        raise _cancelled() from None
                    raise
                except http.client.IncompleteRead as exc:
                    if cancel is not None and cancel.cancelled:
                        raise _cancelled() from None
                    # Keep what arrived before the drop: the retry resumes after it.
                    if exc.partial and done + len(exc.partial) <= limit:
                        fh.write(exc.partial)
                        fh.flush()
                    raise DownloadError(
                        f"incomplete download for {public_url(url)}: {exc}"
                    ) from scrub_exception(exc)
                if not block:
                    if cancel is not None and cancel.cancelled:
                        raise _cancelled()
                    break
                fh.write(block)
                if hashers is not None:
                    for hasher in hashers.values():
                        hasher.update(block)
                done += len(block)
                if done > limit:
                    raise IntegrityError(f"download exceeded {limit} bytes for {url}")
                _emit_progress(emit, "download", done, total)
            fh.flush()
            os.fsync(fh.fileno())

        if total >= 0 and done != total:
            raise DownloadError(f"incomplete download: {done} of {total} bytes")
        if hashers is not None and digests_out is not None:
            for alg, hasher in hashers.items():
                digests_out[alg] = hasher.hexdigest()
        return resumed


RANGE_THRESHOLD = 256 << 20
_MAX_RANGE_WORKERS = 32
#: Byte ranges per connection: a connection that finishes early takes the next range instead of
#: idling while the slowest one finishes the tail (#2263).
_SPANS_PER_WORKER = 2
_MAX_RANGE_SPANS = _MAX_RANGE_WORKERS * _SPANS_PER_WORKER


def range_spans(workers: int) -> int:
    """How many byte ranges a new ranged download of ``workers`` connections is split into."""
    workers = max(1, min(_MAX_RANGE_WORKERS, workers))
    return 1 if workers == 1 else min(_MAX_RANGE_SPANS, workers * _SPANS_PER_WORKER)


class RangeUnsupported(DownloadError):
    """The origin ignored a Range request (e.g. HTTP 200) or returned an unusable Content-Range."""


_RangeUnsupported = RangeUnsupported


def download_range(
    url: str,
    start: int,
    end: int,
    output: Any,
    *,
    expected_total: int | None = None,
    headers: Mapping[str, str] | None = None,
    retries: int = DEFAULT_RETRIES,
    backoff: float = DEFAULT_BACKOFF,
    timeout: int = DEFAULT_TIMEOUT,
    chunk: int = DEFAULT_CHUNK,
    cancel: Cancel | None = None,
    redirect_allowed: Callable[[str], bool] | None = None,
    pool: HttpClientPool | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> str:
    """Fetch inclusive byte range ``start``..``end`` into ``output`` at offset ``start`` (#2117).

    Reuses :func:`_open_stream` (pooled keep-alive, proxy fallback, redirect guard, transfer
    accounting, and retry policy). Returns the hex MD5 of the received bytes. Raises
    :class:`RangeUnsupported` immediately when the server answers non-206 or a mismatched
    ``Content-Range``.
    """
    if start < 0 or end < start:
        raise ValueError(f"invalid byte range: {start}-{end}")
    expected_len = end - start + 1
    req_headers = {
        **dict(headers or {}),
        "Accept-Encoding": "identity",
        "Range": f"bytes={start}-{end}",
    }
    attempts = max(1, retries)
    last_error: Exception | None = None
    attempt = 0
    while attempt < attempts:
        _check_cancel(cancel)
        try:
            with (
                _watch_connect(cancel),
                _open_stream(
                    url,
                    headers=req_headers,
                    timeout=timeout,
                    redirect_allowed=redirect_allowed,
                    pool=pool,
                ) as resp,
            ):
                if isinstance(resp, transfer.Response):
                    resp.cancel = cancel
                status = getattr(resp, "status", None) or resp.getcode()
                if status != 206:
                    raise RangeUnsupported(f"server ignored Range for {url} (HTTP {status})")
                parsed = _parse_content_range(resp.headers.get("Content-Range", ""))
                if parsed is None:
                    raise RangeUnsupported(f"malformed Content-Range for {url}")
                cr_start, cr_end, cr_total = parsed
                if cr_start != start or cr_end != end:
                    raise RangeUnsupported(
                        f"unexpected Content-Range {cr_start}-{cr_end} for {url}"
                    )
                if expected_total is not None and cr_total != -1 and cr_total != expected_total:
                    raise RangeUnsupported(
                        f"unexpected Content-Range total {cr_total} for {url}"
                    )
                output.seek(start)
                hasher = hashlib.md5()
                done = 0
                while True:
                    _check_cancel(cancel)
                    try:
                        block = resp.read(min(chunk, expected_len + 1 - done))
                    except http.client.IncompleteRead as exc:
                        _check_cancel(cancel)
                        raise DownloadError(
                            f"incomplete range download for {public_url(url)}: {exc}"
                        ) from scrub_exception(exc)
                    if not block:
                        _check_cancel(cancel)
                        break
                    done += len(block)
                    if done > expected_len:
                        raise RangeUnsupported(f"range body larger than requested for {url}")
                    output.write(block)
                    hasher.update(block)
                    if on_progress is not None:
                        on_progress(done)
                if done != expected_len:
                    raise DownloadError(
                        f"incomplete range download: {done} of {expected_len} bytes"
                    )
                return hasher.hexdigest()
        except Exception as exc:  # noqa: BLE001 - retry transient network/HTTP errors
            if _is_cancelled(exc):
                raise
            if isinstance(exc, (RedirectRefused, RangeUnsupported)):
                raise
            if isinstance(exc, OSError) and exc.errno in _FATAL_WRITE_ERRNOS:
                if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
                    raise DownloadError("not enough disk space for range download") from (
                        scrub_exception(exc)
                    )
                raise DownloadError(f"cannot write range download: {exc}") from (
                    scrub_exception(exc)
                )
            status = getattr(exc, "status", None)
            if status is not None and 400 <= status < 500 and not transient_status(status):
                raise
            last_error = exc
            attempt += 1
            if attempt >= attempts:
                break
            delay = usable_retry_after(exc)
            if delay is None:
                delay = retry_delay(backoff, attempt)
            _sleep(delay, cancel)
            served_host_pause(exc)
    cause = scrub_exception(last_error) if last_error is not None else None
    raise DownloadError(f"range download failed for {url}: {last_error}") from cause



def _range_paths(part: Path, workers: int) -> list[Path]:
    return [part.with_name(f"{part.name}-{i}") for i in range(workers)]


def _clear_ranges(part: Path, *, force: bool = False) -> None:
    metadata = part.with_name(part.name + ".ranges.json")
    if not force:
        # The identity is written before any spans and removed after them.
        # A single lookup is enough for a download with no range state.
        try:
            metadata.lstat()
        except FileNotFoundError:
            return

    # The previous layout may have used any supported worker count.
    for path in _range_paths(part, _MAX_RANGE_SPANS):
        path.unlink(missing_ok=True)
        path.with_name(path.name + ".done").unlink(missing_ok=True)
    metadata.with_name(metadata.name + ".tmp").unlink(missing_ok=True)
    metadata.unlink(missing_ok=True)


def join_room(url: str, size: int | None, range_workers: int | None = None) -> int:
    """Extra free bytes a download of ``size`` needs beyond the file: one span for a ranged one.

    A ranged download appends its spans to the first one, and each span file goes only after
    its bytes are in the part file, so for a moment one span exists twice (audit 11-30).
    """
    if size is None or size <= RANGE_THRESHOLD or not _pool_can_serve(url):
        return 0
    measurement = transfer.current_transfer()
    count = range_workers if range_workers is not None else getattr(
        measurement, "range_workers", 4
    )
    count = max(1, min(_MAX_RANGE_WORKERS, count))
    return 0 if count <= 1 else -(-size // count)


def _read_range_state(metadata: Path, identity: str) -> tuple[int, int] | None:
    """``(spans, joined)`` saved for ``identity``, or ``None`` (absent, other, unreadable)."""
    try:
        if metadata.is_symlink() or not metadata.is_file():
            return None
        state = json.loads(metadata.read_text())
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(state, dict) or state.get("identity") != identity:
        return None
    spans, joined = state.get("spans"), state.get("joined", 0)
    if (
        not isinstance(spans, int) or isinstance(spans, bool)
        or not 1 <= spans <= _MAX_RANGE_SPANS
        or not isinstance(joined, int) or isinstance(joined, bool)
        or not 0 <= joined <= spans
    ):
        return None
    return spans, joined


def _write_range_state(
    metadata: Path,
    identity: str,
    spans: int,
    joined: int,
    before_write: Callable[[Path], None] | None,
) -> None:
    _run_before_write(before_write, metadata)
    if metadata.is_symlink():
        metadata.unlink()
    # A unique temp file and fsync: a crash must not leave an empty resume record (#2322).
    atomicfile.write(
        metadata,
        json.dumps({"identity": identity, "spans": spans, "joined": joined}),
        make_parent=True,
    )


def _download_ranges(url, part, *, expected_size, workers, headers, timeout,
                     emit, cancel, chunk, redirect_allowed, pool, digests_out=None,
                     hash_algorithms=("sha256", "sha512", "md5"), before_write=None):
    """Return None for a server without Range support; otherwise join verified spans."""
    from concurrent.futures import FIRST_COMPLETED
    from concurrent.futures import wait as wait_futures

    from .runlog import ContextThreadPoolExecutor as ThreadPoolExecutor

    own_pool = pool is None
    clients = pool or HttpClientPool(timeout)
    stop = threading.Event()

    class RangeCancel:
        @property
        def cancelled(self):
            return stop.is_set() or (cancel is not None and cancel.cancelled)

        def raise_if_cancelled(self):
            _check_cancel(cancel)
            if stop.is_set():
                raise _cancelled()

    combined = RangeCancel()
    req_headers = {**dict(headers or {}), "Accept-Encoding": "identity"}
    metadata = part.with_name(part.name + ".ranges.json")
    # The worker count is not part of the identity: it is saved next to it, and a resume keeps
    # the saved span layout whatever the count is now, so finished spans survive (audit 11-30).
    identity = hashlib.sha256(
        json.dumps([url, expected_size, req_headers], sort_keys=True).encode()
    ).hexdigest()
    try:
        with _watch_connect(combined), _open_pooled(
                clients, url, headers={**req_headers, "Range": "bytes=0-0"},
                timeout=timeout, redirect_allowed=redirect_allowed) as response:
            parsed = _parse_content_range(response.headers.get("Content-Range", ""))
            # A valid 206/Content-Range is the proof that Range is honoured. Some
            # origins send it without Accept-Ranges, so that header alone decides
            # nothing; a server that ignores Range answers 200 and falls back.
            if response.status != 206 or parsed != (0, 0, expected_size):
                return None
            response.cancel = combined
            if len(response.read(2)) != 1:
                return None
        release_thread = None if own_pool else getattr(clients, "release_thread", None)
        if release_thread is not None:
            release_thread(reuse=True)
        _run_before_write(before_write, metadata)
        if metadata.is_symlink():
            metadata.unlink()
        saved = _read_range_state(metadata, identity)
        if saved is None:
            # An absent or other identity also invalidates any orphaned spans.
            _clear_ranges(part, force=True)
            spans, joined = range_spans(workers), 0
            _write_range_state(metadata, identity, spans, joined, before_write)
        else:
            spans, joined = saved
        paths = _range_paths(part, spans)
        bounds = [
            (expected_size * i // spans, expected_size * (i + 1) // spans - 1)
            for i in range(spans)
        ]
        if joined:
            # The first ``joined`` spans were already appended to the part file (and their
            # span files removed): only a part file holding at least those bytes proves it.
            try:
                have = part.lstat().st_size if not part.is_symlink() else -1
            except OSError:
                have = -1
            if have < bounds[joined - 1][1] + 1:
                joined = 0
                _write_range_state(metadata, identity, spans, joined, before_write)
        resumed = joined > 0 or any(
            p.exists() or p.with_name(p.name + ".done").exists() for p in paths
        )
        progress_lock = threading.Lock()
        amounts = [0] * spans

        def fetch(index):
            ok = False
            try:
                start, end = bounds[index]
                if index < joined:
                    with progress_lock:
                        amounts[index] = end - start + 1
                    ok = True
                    return
                path = paths[index]
                done_path = path.with_name(path.name + ".done")
                _run_before_write(before_write, path)
                _run_before_write(before_write, done_path)
                _drop_symlinked_part(path)
                _drop_symlinked_part(done_path)
                if done_path.exists() and done_path.stat().st_size == end - start + 1:
                    with progress_lock:
                        amounts[index] = end - start + 1
                    ok = True
                    return
                done_path.unlink(missing_ok=True)
                combined.raise_if_cancelled()
                offset = path.stat().st_size if path.exists() else 0
                # Only .done proves that EOF was checked. A full unfinished span
                # may have been interrupted before that check, so fetch it again.
                if offset >= end - start + 1:
                    path.unlink()
                    offset = 0
                if offset < end - start + 1:
                    span_headers = {**req_headers, "Range": f"bytes={start + offset}-{end}"}
                    with _watch_connect(combined), _open_pooled(
                        clients, url, headers=span_headers, timeout=timeout,
                        redirect_allowed=redirect_allowed,
                    ) as response:
                        response.cancel = combined
                        if (response.status != 206
                                or _parse_content_range(response.headers.get("Content-Range", ""))
                                != (start + offset, end, expected_size)):
                            raise _RangeUnsupported("server stopped honouring download ranges")
                        _run_before_write(before_write, path)
                        # A pool the caller owns is not closed on Stop, so shut this worker's
                        # own socket: a stalled read then ends at once (#1854).
                        with _open_part(path, "ab" if offset else "wb") as output, \
                                _stop_shuts_the_socket(_response_socket(response), combined):
                            done = offset
                            while True:
                                combined.raise_if_cancelled()
                                try:
                                    block = response.read(min(chunk, end - start + 2 - done))
                                except (OSError, ValueError):
                                    # The Stop watcher shut the socket (TLS may say ValueError).
                                    if combined.cancelled:
                                        raise _cancelled() from None
                                    raise
                                except http.client.IncompleteRead as exc:
                                    combined.raise_if_cancelled()
                                    # Keep what arrived: the retry resumes after it.
                                    if exc.partial and done + len(exc.partial) <= end - start + 1:
                                        output.write(exc.partial)
                                        output.flush()
                                    raise DownloadError("incomplete range body") from exc
                                if not block:
                                    combined.raise_if_cancelled()
                                    break
                                done += len(block)
                                if done > end - start + 1:
                                    path.unlink(missing_ok=True)
                                    raise DownloadError("range body is larger than requested")
                                output.write(block)
                                with progress_lock:
                                    amounts[index] = done
                                    _emit_progress(emit, "download", sum(amounts), expected_size)
                            output.flush()
                            os.fsync(output.fileno())
                        if done != end - start + 1:
                            raise DownloadError("incomplete range body")
                _run_before_write(before_write, path)
                _run_before_write(before_write, done_path)
                os.replace(path, done_path)
                emit(Event("log", "Download part finished", data={"range_finished": index}))
                ok = True
            finally:
                if release_thread is not None:
                    release_thread(reuse=ok)

        executor = ThreadPoolExecutor(
            # A saved layout may hold more spans than the connections allowed now.
            max_workers=max(1, min(workers, spans)),
            initializer=transfer.inherit_transfer,
            initargs=(transfer.current_transfer(),),
        )
        futures = []
        try:
            futures = [executor.submit(fetch, i) for i in range(spans)]
            pending = set(futures)
            poll_timeout = 0.05 if cancel is not None else None
            while pending:
                combined.raise_if_cancelled()
                done_set, pending = wait_futures(
                    pending, timeout=poll_timeout, return_when=FIRST_COMPLETED
                )
                if done_set:
                    for future in futures:
                        if future in done_set:
                            future.result()
        except BaseException:
            stop.set()
            for future in futures:
                future.cancel()
            if own_pool:
                # Close sockets before waiting on workers so a stalled read wakes at once (#1854).
                clients.close()
            raise
        finally:
            executor.shutdown(wait=True)
        _check_cancel(cancel)
        # All parts are on disk and the bar says 100%; joining and hashing the whole file
        # takes a while on a large runner, so name it instead of leaving a finished bar.
        emit(Event("step", "Checking the download…", data={"stage": "verify"}))
        hashers = (
            {alg: _new_hasher(alg) for alg in hash_algorithms}
            if digests_out is not None
            else None
        )

        def take(block: bytes) -> None:
            if hashers is not None:
                for hasher in hashers.values():
                    hasher.update(block)

        # Join in place: the first span file becomes the part file and every later span is
        # appended, made durable, recorded and only then removed. Writing a fresh copy needed
        # the whole file's room twice; this needs one span more than the file (audit 11-30).
        # A Stop here keeps what is joined: the saved state says how many spans the part holds.
        done_paths = [p.with_name(p.name + ".done") for p in paths]
        if joined == 0:
            _run_before_write(before_write, part)
            _drop_symlinked_part(part)
            _run_before_write(before_write, done_paths[0])
            os.replace(done_paths[0], part)
            joined = 1
            _write_range_state(metadata, identity, spans, joined, before_write)
        _run_before_write(before_write, part)
        _drop_symlinked_part(part)
        with _open_part(part, "r+b") as output:
            output.truncate(bounds[joined - 1][1] + 1)
            while block := output.read(chunk):
                _check_cancel(cancel)
                take(block)
            for index in range(joined, spans):
                with open(done_paths[index], "rb") as source:
                    while block := source.read(chunk):
                        _check_cancel(cancel)
                        output.write(block)
                        take(block)
                output.flush()
                os.fsync(output.fileno())
                _write_range_state(metadata, identity, spans, index + 1, before_write)
                done_paths[index].unlink()
            output.flush()
            os.fsync(output.fileno())
        if hashers is not None and digests_out is not None:
            for alg, hasher in hashers.items():
                digests_out[alg] = hasher.hexdigest()
        return resumed
    except ProxyNotSupported:
        # A redirect may reach a proxy the pool cannot use; urllib handles it.
        return None
    except _RangeUnsupported:
        _clear_ranges(part)
        return None
    finally:
        if own_pool:
            clients.close()


def download(
    url: str,
    dest: str | os.PathLike[str],
    *,
    expected_sha256: str | None = None,
    expected_sha512: str | None = None,
    expected_md5: str | None = None,
    expected_crc32: str | None = None,
    expected_crc64: int | None = None,
    expected_size: int | None = None,
    headers: Mapping[str, str] | None = None,
    retries: int = DEFAULT_RETRIES,
    backoff: float = DEFAULT_BACKOFF,
    timeout: int = DEFAULT_TIMEOUT,
    chunk: int = DEFAULT_CHUNK,
    resume: bool = True,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    redirect_allowed: Callable[[str], bool] | None = None,
    pool: HttpClientPool | None = None,
    range_workers: int | None = None,
    before_write: Callable[[Path], None] | None = None,
) -> DownloadResult:
    """Download ``url`` to ``dest`` atomically.

    Retries transient network errors with exponential backoff. The file is
    verified against any provided ``expected_*`` digest and ``expected_size``
    before ``os.replace`` puts it in place; a mismatch raises
    :class:`IntegrityError` and leaves no partial file at ``dest``.
    """
    try:
        return _download_guarded(
            url,
            dest,
            expected_sha256=expected_sha256,
            expected_sha512=expected_sha512,
            expected_md5=expected_md5,
            expected_crc32=expected_crc32,
            expected_crc64=expected_crc64,
            expected_size=expected_size,
            headers=headers,
            retries=retries,
            backoff=backoff,
            timeout=timeout,
            chunk=chunk,
            resume=resume,
            emit=emit,
            cancel=cancel,
            redirect_allowed=redirect_allowed,
            pool=pool,
            range_workers=range_workers,
            before_write=before_write,
        )
    except _BeforeWriteRefused as refusal:
        raise refusal.inner from None


def _download_guarded(
    url: str,
    dest: str | os.PathLike[str],
    *,
    expected_sha256: str | None = None,
    expected_sha512: str | None = None,
    expected_md5: str | None = None,
    expected_crc32: str | None = None,
    expected_crc64: int | None = None,
    expected_size: int | None = None,
    headers: Mapping[str, str] | None = None,
    retries: int = DEFAULT_RETRIES,
    backoff: float = DEFAULT_BACKOFF,
    timeout: int = DEFAULT_TIMEOUT,
    chunk: int = DEFAULT_CHUNK,
    resume: bool = True,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    redirect_allowed: Callable[[str], bool] | None = None,
    pool: HttpClientPool | None = None,
    range_workers: int | None = None,
    before_write: Callable[[Path], None] | None = None,
) -> DownloadResult:
    say = emitter(emit)
    destination = Path(dest).expanduser()
    part = destination.with_name(destination.name + ".part")
    _run_before_write(before_write, destination)
    _run_before_write(before_write, part)
    destination.parent.mkdir(parents=True, exist_ok=True)
    _drop_symlinked_part(part)

    wanted: list[str] = []
    if expected_sha256:
        wanted.append("sha256")
    if expected_sha512:
        wanted.append("sha512")
    if expected_md5:
        wanted.append("md5")
    if expected_crc32:
        wanted.append("crc32")
    if expected_crc64 is not None:
        wanted.append("crc64")
    # Compute only the digests the caller asked to check (#2281); keep sha256/sha512 when none
    # was named so callers that read DownloadResult.sha256/sha512 keep working.
    algorithms = tuple(wanted) if wanted else ("sha256", "sha512")

    if resume and (wanted or expected_size is not None):
        # Hash the staged file once and promote it only when it matches. The digest and the
        # rename must not swap places: a Stop during the hash (or a read error) may not
        # leave a file at the destination that this call did not verify (#1853).
        digests: dict[str, str] | None = None
        if part.is_file():
            size = part.stat().st_size
            if expected_size is None or size == expected_size:
                digests = hash_file(part, algorithms, cancel=cancel)
                if _check_expected_digests(
                    digests,
                    destination.name,
                    expected_sha256=expected_sha256,
                    expected_sha512=expected_sha512,
                    expected_md5=expected_md5,
                    expected_crc32=expected_crc32,
                    expected_crc64=expected_crc64,
                ):
                    digests = None
        if digests is not None:
            _check_cancel(cancel)  # a cancelled call never promotes a cached part (#1469)
            _run_before_write(before_write, part)
            _run_before_write(before_write, destination)
            os.replace(part, destination)
            _clear_ranges(part)
            say(Event("log", f"reused verified download: {destination.name}"))
            return DownloadResult(
                destination,
                size,
                digests.get("sha256", ""),
                digests.get("sha512", ""),
                resumed=True,
                md5=digests.get("md5", ""),
                crc32=digests.get("crc32", ""),
                crc64=int(digests["crc64"], 16) if "crc64" in digests else None,
            )

    measurement = transfer.current_transfer()
    count = range_workers if range_workers is not None else getattr(measurement, "range_workers", 4)
    count = max(1, min(_MAX_RANGE_WORKERS, count))
    use_ranges = (expected_size is not None and expected_size > RANGE_THRESHOLD
                  and count > 1 and _pool_can_serve(url))
    if not resume:
        _clear_ranges(part)

    last_error: Exception | None = None
    resumed = False
    attempts = max(1, retries)
    attempt = 0
    refetch_clean = False
    while attempt < attempts:
        completed = False
        try:
            inline_digests: dict[str, str] = {}
            ranged = None
            write_extra: dict[str, Any] = (
                {"before_write": before_write} if before_write is not None else {}
            )
            if use_ranges:
                ranged = _download_ranges(
                    url, part, expected_size=expected_size, workers=count,
                    headers=headers, timeout=timeout, emit=say, cancel=cancel,
                    chunk=chunk, redirect_allowed=redirect_allowed, pool=pool,
                    digests_out=inline_digests, hash_algorithms=algorithms, **write_extra,
                )
                if ranged is None:
                    use_ranges = False
            resumed = ranged if ranged is not None else _download_once(
                url,
                part,
                headers=headers,
                timeout=timeout,
                resume=resume and not refetch_clean,
                emit=say,
                cancel=cancel,
                chunk=chunk,
                expected_size=expected_size,
                redirect_allowed=redirect_allowed,
                pool=pool,
                digests_out=inline_digests,
                hash_algorithms=algorithms,
                **write_extra,
            )
            completed = True
            size = part.stat().st_size
            if all(alg in inline_digests for alg in algorithms):
                digests = inline_digests
            else:
                digests = hash_file(part, algorithms, cancel=cancel)
            if expected_size is not None and size != expected_size:
                raise IntegrityError(
                    f"size mismatch for {destination.name}: {size} != {expected_size}"
                )
            mismatch = _check_expected_digests(
                digests,
                destination.name,
                expected_sha256=expected_sha256,
                expected_sha512=expected_sha512,
                expected_md5=expected_md5,
                expected_crc32=expected_crc32,
                expected_crc64=expected_crc64,
            )
            if mismatch is not None:
                raise IntegrityError(mismatch)
            # The commit point: once renamed, the download is done, Cancel or not (#1469).
            _check_cancel(cancel)
            _run_before_write(before_write, part)
            _run_before_write(before_write, destination)
            os.replace(part, destination)
            _fsync_dir(destination.parent)
            _clear_ranges(part)
            say(
                Event(
                    "log",
                    f"verified {destination.name} ({size} bytes)",
                    data={
                        "sha256": digests.get("sha256", ""),
                        "sha512": digests.get("sha512", ""),
                    },
                )
            )
            return DownloadResult(
                destination,
                size,
                digests.get("sha256", ""),
                digests.get("sha512", ""),
                resumed=resumed,
                md5=digests.get("md5", ""),
                crc32=digests.get("crc32", ""),
                crc64=int(digests["crc64"], 16) if "crc64" in digests else None,
            )
        except IntegrityError:
            # A corrupt transfer (bad hash/size after the bytes arrived) is not
            # worth retrying byte for byte: drop the part and refetch once from
            # zero, which recovers from a stale/wrong-prefix ``.part`` instead
            # of failing the call. Protocol-level failures raised *inside* the
            # transfer (e.g. an oversized body) are not retried: the server
            # would just repeat them.
            _remove(part)
            _clear_ranges(part, force=True)
            if completed and not refetch_clean:
                refetch_clean = True
                say(
                    Event(
                        "log",
                        f"integrity check failed for {destination.name}; retrying from scratch",
                    )
                )
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - retry everything transient
            if _is_cancelled(exc):
                # Keep the partial bytes: the next call resumes from them and
                # the final hash check still guards the finished file.
                _remove_if_empty(part)
                raise
            if isinstance(exc, RedirectRefused):
                _remove_if_empty(part)  # the same redirect would be refused again
                raise
            if isinstance(exc, OSError) and exc.errno in _FATAL_WRITE_ERRNOS:
                # A full/read-only/unwritable destination will fail the same way
                # on every retry; tell the user what to fix instead.
                _remove_if_empty(part)
                if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
                    raise DownloadError(
                        f"not enough disk space to download {destination.name}"
                    ) from scrub_exception(exc)
                raise DownloadError(f"cannot write to {destination}") from scrub_exception(exc)
            status = getattr(exc, "status", None)
            if status is not None and 400 <= status < 500 and not transient_status(status):
                # A 403/404 (etc.) is permanent: re-requesting it only wastes
                # time and can look like abuse. 408, 425 and 429 mean "try again
                # later" (429 may carry Retry-After), so those keep retrying.
                _remove_if_empty(part)
                raise
            last_error = exc
            attempt += 1
            if attempt >= attempts:
                break
            delay = usable_retry_after(exc)
            if delay is None:
                delay = retry_delay(backoff, attempt)
            say(
                Event(
                    "log",
                    f"download error ({exc}); retrying in {delay:.0f}s",
                    data={"attempt": attempt, "retries": attempts},
                )
            )
            _sleep(delay, cancel)
            served_host_pause(exc)

    _remove_if_empty(part)  # a network failure keeps what arrived, so a retry resumes
    cause = scrub_exception(last_error) if last_error is not None else None
    raise DownloadError(f"download failed for {url}: {last_error}") from cause


def remote_size(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    redirect_allowed: Callable[[str], bool] | None = None,
) -> int | None:
    """Best-effort size of ``url`` via HEAD (or a one-byte ranged GET); ``None`` if unknown.

    Used to run a disk-space check before a large download. Servers that
    reject HEAD, hide the length, or are unreachable simply yield ``None`` and
    the caller skips the check. Redirects go through :class:`_SafeRedirectHandler`
    (like :func:`http_open`), so a supplied ``redirect_allowed`` allow-list is
    enforced per hop and credentials never follow a cross-origin/downgrade hop
    (N1).
    """
    opener = _build_opener(redirect_allowed)
    size = _size_from(opener, _request(url, headers), "HEAD", timeout)
    if size is not None:
        return size
    # Signing CDNs often answer HEAD with 403/405 while GET works: ask for one byte and
    # read the total from Content-Range instead.
    ranged = _request(url, {**(headers or {}), "Range": "bytes=0-0"})
    return _size_from(opener, ranged, "GET", timeout)


def _size_from(opener, request, method: str, timeout: int) -> int | None:
    request.method = method
    try:
        with opener.open(request, timeout=timeout) as response:
            ranged = response.headers.get("Content-Range", "")
            total = ranged.rpartition("/")[2]
            if ranged and not total.isdigit():
                # "bytes 0-0/*": the length of the slice is not the size of the object (#930).
                return None
            length = total if total.isdigit() else response.headers.get("Content-Length")
    except Exception:  # noqa: BLE001 - an unknown size is not an error
        return None
    try:
        size = int(length)
    except (TypeError, ValueError):
        return None
    return size if size >= 0 else None


def download_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> bytes:
    return http_get(url, headers=headers, timeout=timeout)


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _remove_if_empty(path: Path) -> None:
    try:
        if path.stat().st_size == 0:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _fsync_dir(directory: Path) -> None:
    """Best-effort fsync of ``directory`` so the rename is durable."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _sleep(seconds: float, cancel: Cancel | None) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cancel is not None and cancel.cancelled:
            raise _cancelled()
        time.sleep(max(0.0, min(0.2, deadline - time.monotonic())))


def _check_cancel(cancel: Cancel | None) -> None:
    if cancel is not None and cancel.cancelled:
        raise _cancelled()


def _cancelled() -> BaseException:
    from .events import Cancelled

    return Cancelled("download cancelled")


def _is_cancelled(exc: BaseException) -> bool:
    from .events import Cancelled

    return isinstance(exc, Cancelled)


# ---------------------------------------------------------------------------
# keep-alive streaming (used by the parallel Yostar sync)
# ---------------------------------------------------------------------------
class HttpResponse:
    """Thin wrapper over ``http.client.HTTPResponse`` for streaming reads."""

    __slots__ = ("status", "headers", "_response", "_conn")

    def __init__(
        self,
        response: http.client.HTTPResponse,
        conn: http.client.HTTPConnection | None = None,
    ) -> None:
        self._response = response
        #: The pooled connection this response came from; closed with a half-read body.
        self._conn = conn
        self.status = response.status
        self.headers = response.headers

    def read(self, amount: int = -1) -> bytes:
        return self._response.read(amount)

    def header(self, name: str, default: str | None = None) -> str | None:
        return self._response.getheader(name, default)

    def close(self) -> None:
        # http.client marks a response closed once its body is read to the end. Anything
        # else leaves body bytes on the socket that the next request on this keep-alive
        # connection would read as its own response (#767), so drop the connection;
        # http.client reconnects on the next request.
        unread = not getattr(self._response, "isclosed", lambda: True)()
        # A body that ended early (``length`` still owed) leaves a dead socket: drop it too.
        unread = unread or bool(getattr(self._response, "length", None))
        try:
            self._response.close()
        except OSError:
            pass
        if unread and self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass

    def __enter__(self) -> HttpResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        self.close()
        return False


class HttpClientPool:
    """Per-thread keep-alive HTTP(S) connections.

    ``urllib`` opens a fresh socket (and pays a TLS handshake) for every
    request, which dominates a sync made of thousands of small files.
    ``http.client`` transparently reuses a connection once its response body
    has been fully consumed, so each worker thread keeps its own connection
    keyed by origin.  ``HTTPConnection`` is not thread-safe, hence the
    thread-local store and the global registry used to close every socket.
    """

    def __init__(self, timeout: int = DEFAULT_TIMEOUT) -> None:
        self.timeout = timeout
        self._local = threading.local()
        self._lock = threading.Lock()
        self._all: list[http.client.HTTPConnection] = []
        self._idle: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def _store(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        store = getattr(self._local, "connections", None)
        if store is None:
            store = {}
            self._local.connections = store
        return store

    def _connection(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: int,
        reuse_idle: bool = True,
    ) -> http.client.HTTPConnection:
        if self._closed:
            # Stop closed the pool: a worker its socket shutdown woke must not dial again
            # and wait out a fresh timeout (Neon r1, packsec).
            raise OSError("download pool is closed")
        key = (scheme, host, port)
        store = self._store()
        conn = store.get(key)
        if conn is not None:
            return conn
        if reuse_idle:
            while True:
                with self._lock:
                    bucket = self._idle.get(key)
                    recycled = bucket.pop() if bucket else None
                if recycled is None:
                    break
                sock = getattr(recycled, "sock", None)
                if sock is not None:
                    try:
                        recycled.timeout = timeout
                        sock.settimeout(timeout)
                        store[key] = recycled
                        return recycled
                    except OSError:
                        pass
                try:
                    recycled.close()
                except OSError:
                    pass
                with self._lock:
                    if recycled in self._all:
                        self._all.remove(recycled)
        proxy = _proxy_for(scheme, host)
        if scheme == "https":
            if proxy is None:
                conn = http.client.HTTPSConnection(
                    host, port, timeout=timeout, context=tls.ssl_context()
                )
            else:
                conn = http.client.HTTPSConnection(
                    proxy[0], proxy[1], timeout=timeout, context=tls.ssl_context()
                )
                conn.set_tunnel(host, port, headers=proxy[2])
        elif proxy is None:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(proxy[0], proxy[1], timeout=timeout)
        with self._lock:
            if self._closed:
                raise OSError("download pool is closed")
            self._all.append(conn)
        store[key] = conn
        return conn

    def _forget(self, scheme: str, host: str, port: int) -> None:
        conn = self._store().pop((scheme, host, port), None)
        if conn is None:
            return
        try:
            conn.close()
        except OSError:
            pass
        with self._lock:
            if conn in self._all:
                self._all.remove(conn)

    def release_thread(self, *, reuse: bool = True) -> None:
        """Hand this thread's connections back to the shared idle pool, or close them."""
        store = self._store()
        if not store:
            return
        items = list(store.items())
        store.clear()
        to_close: list[http.client.HTTPConnection] = []
        with self._lock:
            for key, conn in items:
                if reuse and not self._closed and getattr(conn, "sock", None) is not None:
                    self._idle.setdefault(key, []).append(conn)
                else:
                    if conn in self._all:
                        self._all.remove(conn)
                    to_close.append(conn)
        for conn in to_close:
            try:
                conn.close()
            except OSError:
                pass

    def open(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: int | None = None,
        redirects: int = 5,
        redirect_allowed: Callable[[str], bool] | None = None,
        strict_proxy: bool = True,
        cancel: Cancel | None = None,
    ) -> HttpResponse:
        """Issue a GET, following redirects, and return a streaming response.

        Credentials are dropped when a redirect leaves the original origin, and
        an ``https``→``http`` downgrade is refused. ``redirect_allowed``, when
        supplied, is consulted with the absolute target of each hop and a
        ``False`` return aborts the request (used by callers with a host
        allow-list). With ``cancel``, Stop also ends a connect still waiting (#1918); a
        download's own token reaches it without this, through :func:`_watch_connect`.
        """
        with _watch_connect(cancel):
            pause_for_host(url, _DIAL_CANCEL.get())
            return self._open(
                url,
                headers=headers,
                timeout=timeout,
                redirects=redirects,
                redirect_allowed=redirect_allowed,
                strict_proxy=strict_proxy,
            )

    def _open(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None,
        timeout: int | None,
        redirects: int,
        redirect_allowed: Callable[[str], bool] | None,
        strict_proxy: bool,
    ) -> HttpResponse:
        request_headers = {"Accept": "*/*"}
        if headers:
            request_headers.update({str(k): str(v) for k, v in headers.items()})
        current = url
        origin = _split_url(current)[:3]
        for _ in range(redirects + 1):
            scheme, host, port, path = _split_url(current)
            deadline = timeout or self.timeout
            proxy = _proxy_for(scheme, host)
            if strict_proxy and proxy is None and _proxy_configured(scheme, host):
                # Every hop is checked: a redirect can move to a scheme the proxy covers.
                raise ProxyNotSupported(f"the proxy configured for {scheme} is not supported here")
            conn = self._connection(scheme, host, port, deadline)
            conn._create_connection = _dial  # type: ignore[attr-defined]  # Stop (#1918)
            send_headers = {"User-Agent": user_agent(current), **request_headers}
            if proxy is not None and scheme == "http":
                # A plain-HTTP proxy wants the absolute URL and its own credentials.
                path = current
                send_headers = {**send_headers, **proxy[2]}
            opened = getattr(conn, "sock", None) is None
            try:
                conn.request("GET", path, headers=send_headers)
                response = conn.getresponse()
            except socket.gaierror:
                # A failed lookup is not a stale connection: retrying at once only repeats
                # the lookup, which a rate-limiting resolver counts against us (#767).
                self._forget(scheme, host, port)
                raise
            except (http.client.HTTPException, OSError):
                # A pooled keep-alive connection may have been closed by the
                # peer; drop only this failed socket (not healthy idle siblings)
                # and retry once on a fresh connection.
                self._forget(scheme, host, port)
                conn = self._connection(scheme, host, port, deadline, False)
                conn._create_connection = _dial  # type: ignore[attr-defined]
                opened = getattr(conn, "sock", None) is None
                conn.request("GET", path, headers=send_headers)
                response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                # Drain a bounded amount only; a hostile 3xx can advertise an
                # arbitrarily large body. If it was not fully read the
                # connection cannot be reused, so drop it.
                response.read(REDIRECT_DRAIN_BYTES)
                finished = getattr(response, "isclosed", lambda: True)()
                if not finished:
                    with contextlib.suppress(Exception):
                        response.close()
                    self._forget(scheme, host, port)
                if not location:
                    raise DownloadError(f"redirect without Location for {current}")
                target, keep = check_redirect(
                    current, location, origin=origin, redirect_allowed=redirect_allowed
                )
                if not keep:
                    # Never forward credentials to a different origin.
                    request_headers = {
                        k: v
                        for k, v in request_headers.items()
                        if k.lower() not in CREDENTIAL_HEADERS
                    }
                current = target
                continue
            return transfer.Response(HttpResponse(response, conn), current, opened)
        raise DownloadError(f"too many redirects for {url}")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._idle.clear()
            connections, self._all = self._all, []
        for conn in connections:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                # Wake a worker blocked in a stalled response read: close() alone leaves it
                # waiting for the socket timeout (Neon 2, cancel while a pack stalls).
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass


def proxy_url(scheme: str, host: str) -> str:
    """The proxy the environment names for ``scheme``/``host`` ("" for a direct connection).

    The one rule for which proxy applies: ``http_proxy``/``https_proxy``/``no_proxy``, like
    urllib. ``ALL_PROXY`` is not used by downloads.
    """
    try:
        value = urllib.request.getproxies().get(scheme)
        return "" if not value or urllib.request.proxy_bypass(host) else value
    except ValueError:
        return ""


def _proxy_configured(scheme: str, host: str) -> bool:
    """Whether the environment names any proxy (of any type) for ``scheme``/``host``."""
    return bool(proxy_url(scheme, host))


def _proxy_hint(url: str) -> str:
    """What to say after a failed request when its proxy setting names a SOCKS proxy."""
    parts = urllib.parse.urlsplit(url)
    if not proxy_url(parts.scheme, parts.hostname or "").lower().startswith("socks"):
        return ""
    return (
        f" ({parts.scheme}_proxy names a SOCKS proxy, which Nadare cannot use: "
        "set it to the proxy's http:// address)"
    )


def _proxy_for(scheme: str, host: str) -> tuple[str, int, dict[str, str]] | None:
    """The ``http://`` proxy the environment names for ``scheme``/``host``, if any.

    Honours ``http_proxy``/``https_proxy``/``no_proxy`` like the urllib paths do.
    Returns ``(proxy_host, proxy_port, proxy_headers)``.
    """
    try:
        value = proxy_url(scheme, host)
        if not value:
            return None
        parsed = urllib.parse.urlparse(value if "//" in value else f"http://{value}")
        if parsed.scheme != "http" or not parsed.hostname:
            return None
        port = parsed.port or 80
    except ValueError:
        return None
    headers: dict[str, str] = {}
    if parsed.username is not None:
        token = base64.b64encode(
            f"{urllib.parse.unquote(parsed.username)}:"
            f"{urllib.parse.unquote(parsed.password or '')}".encode()
        ).decode("ascii")
        headers["Proxy-Authorization"] = f"Basic {token}"
    return parsed.hostname, port, headers


def _split_url(url: str) -> tuple[str, str, int, str]:
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise DownloadError(f"unsupported URL scheme: {url!r}")
    try:
        host = parsed.hostname
    except ValueError as exc:
        raise DownloadError(f"invalid URL host: {url!r}") from scrub_exception(exc)
    if not host:
        raise DownloadError(f"URL has no host: {url!r}")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        # A malformed port (e.g. ``https://host:abc/``) must not escape as a
        # raw ``ValueError`` from the redirect path (N4).
        raise DownloadError(f"invalid port in URL: {url!r}") from scrub_exception(exc)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return scheme, host, port, path


@dataclass
class StreamResult:
    path: Path
    size: int
    resumed: bool = False


def stream_download(
    url: str,
    dest: str | os.PathLike[str],
    *,
    pool: HttpClientPool,
    hasher: Any | None = None,
    expected_size: int | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    chunk: int = DEFAULT_CHUNK,
    resume: bool = True,
    redirect_allowed: Callable[[str], bool] | None = None,
    cancel: Cancel | None = None,
    on_progress: Callable[[int, int, int], None] | None = None,
) -> StreamResult:
    """Stream ``url`` into ``dest`` + ``.part``, hashing bytes as they arrive.

    When the part file already exists the transfer resumes with a ``Range``
    request and ``hasher`` is seeded once from the existing bytes, so the CRC
    is computed without a second full read after the download.  The hasher must
    start empty; if the server refuses the range (a ``200`` restart) it is used
    as-is rather than reset, so it must not carry stale state.  The caller owns
    verification and the final ``os.replace``; on cancellation the part file is
    deliberately kept so a later run can resume it.
    """
    destination = Path(dest).expanduser()
    part = destination.with_name(destination.name + ".part")
    _drop_symlinked_part(part)
    offset = part.stat().st_size if (resume and part.exists()) else 0
    if offset and expected_size is not None and offset > expected_size:
        # A part file larger than the file can never be resumed.
        part.unlink(missing_ok=True)
        offset = 0

    request_headers = dict(headers or {})
    if offset:
        request_headers["Range"] = f"bytes={offset}-"
    _check_cancel(cancel)
    with _watch_connect(cancel):
        response = pool.open(
            url, headers=request_headers, timeout=timeout, redirect_allowed=redirect_allowed
        )
    if response.status == 416 and offset:
        # "Range not satisfiable": the part file is already as long as the
        # file (cancelled right after the last byte) or otherwise unusable.
        # Resuming can never succeed, so start this file over.
        response.close()
        part.unlink(missing_ok=True)
        return stream_download(
            url,
            dest,
            pool=pool,
            hasher=hasher,
            expected_size=expected_size,
            headers=headers,
            timeout=timeout,
            chunk=chunk,
            resume=False,
            redirect_allowed=redirect_allowed,
            cancel=cancel,
            on_progress=on_progress,
        )
    if isinstance(response, transfer.Response):
        response.cancel = cancel
    try:
        length = response.header("Content-Length")
        known_total = int(length) if length else -1
        if response.status == 206 and offset:
            parsed = _parse_content_range(response.header("Content-Range", "") or "")
            if parsed is None:
                raise DownloadError(f"malformed Content-Range for {url}")
            start, _end, total = parsed
            if start != offset:
                raise DownloadError(f"server resumed at {start}, expected {offset}")
            mode, done, resumed = "ab", offset, True
            # Seed the hasher only here, from the bytes already on disk; the
            # 200 branch below therefore never needs a (possibly absent)
            # ``hasher.reset()`` to discard stale input.
            if hasher is not None:
                with _open_part(part, "rb") as fh:
                    while True:
                        block = fh.read(chunk)
                        if not block:
                            break
                        hasher.update(block)
        elif response.status == 206:
            # We sent no Range, so a partial body is a fragment, not the file.
            raise DownloadError(f"unexpected 206 Partial Content for {url}")
        elif 200 <= response.status < 300:
            offset, mode, done, resumed = 0, "wb", 0, False
            total = known_total
        else:
            raise DownloadError(f"HTTP {response.status} for {url}")

        limit = expected_size if expected_size is not None else MAX_DOWNLOAD_BYTES
        if total > limit:
            raise DownloadError(f"download larger than expected: {total} > {limit} bytes")
        _check_cancel(cancel)  # opening for a restart empties the part a later run could resume
        part.parent.mkdir(parents=True, exist_ok=True)
        with _open_part(part, mode) as fh, _stop_shuts_the_socket(
            _response_socket(response), cancel
        ):
            while True:
                if cancel is not None and cancel.cancelled:
                    raise _cancelled()
                try:
                    block = response.read(chunk)
                except (OSError, ValueError):
                    # The Stop watcher shut the socket (TLS may say ValueError).
                    if cancel is not None and cancel.cancelled:
                        raise _cancelled() from None
                    raise
                except http.client.IncompleteRead as exc:
                    if cancel is not None and cancel.cancelled:
                        raise _cancelled() from None
                    # Keep what arrived before the drop: a resumed run continues after it.
                    if exc.partial and done + len(exc.partial) <= limit:
                        fh.write(exc.partial)
                        fh.flush()
                        if hasher is not None:
                            hasher.update(exc.partial)
                    raise DownloadError(
                        f"incomplete download for {public_url(url)}: {exc}"
                    ) from scrub_exception(exc)
                if not block:
                    if cancel is not None and cancel.cancelled:
                        raise _cancelled()
                    break
                fh.write(block)
                if hasher is not None:
                    hasher.update(block)
                done += len(block)
                if done > limit:
                    fh.close()
                    part.unlink(missing_ok=True)
                    raise DownloadError(f"download exceeded {limit} bytes for {url}")
                if on_progress is not None:
                    on_progress(len(block), done, total)
            fh.flush()
            os.fsync(fh.fileno())

        if total >= 0 and done != total:
            raise DownloadError(f"incomplete download: {done} of {total} bytes")
        if expected_size is not None and done != expected_size:
            raise DownloadError(f"size mismatch: {done} != {expected_size}")
        return StreamResult(destination, done, resumed)
    finally:
        response.close()
