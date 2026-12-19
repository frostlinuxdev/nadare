# SPDX-License-Identifier: GPL-3.0-or-later
"""Bounded reads for streamed and buffered HTTP responses."""

from collections.abc import Callable
from typing import Any


def _content_length(headers: Any) -> int | None:
    if headers is None:
        return None
    try:
        raw = headers.get("Content-Length") or headers.get("content-length")
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def read_capped(
    resp: Any, cap: int, too_large: Callable[[int | None], Exception]
) -> bytes:
    """Read a response body, aborting once it would exceed ``cap`` bytes."""
    declared = _content_length(getattr(resp, "headers", None))
    if declared is not None and declared > cap:
        raise too_large(declared)
    chunks = getattr(resp, "iter_content", None)
    if callable(chunks):
        buf = bytearray()
        for chunk in chunks(chunk_size=65536):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > cap:
                raise too_large(None)
        return bytes(buf)
    body = getattr(resp, "content", b"") or b""
    if len(body) > cap:
        raise too_large(None)
    return body
