# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The one way a signed document from the index is read.

The hold list, the runner list, the safety list and the patch tool indexes are JSON signed with
the release key. Each is checked here, over its exact bytes and before any field is parsed.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from . import indexfetch, releasesig

MAX_BODY = 64 * 1024
MAX_SIGNATURE = 16 * 1024


def parse(body: bytes, signature: str, *, max_body: int = MAX_BODY) -> Any:
    """The JSON in ``body`` once ``signature`` proves it; raises otherwise.

    A field given twice is refused: two readers could each take another one.
    """
    if not body or len(body) > max_body:
        raise ValueError("invalid body")
    if not signature or len(signature) > MAX_SIGNATURE:
        raise ValueError("invalid signature")
    releasesig.verify_bytes(body, signature)
    return json.loads(body.decode("utf-8"), object_pairs_hook=indexfetch.unique_fields)


def open_envelope(envelope: Any, *, max_body: int = MAX_BODY) -> tuple[Any, str]:
    """The document in a ``{"body", "signature"}`` pair, and the sha256 of its body."""
    if not isinstance(envelope, dict):
        raise ValueError("missing signed body")
    body, signature = envelope.get("body"), envelope.get("signature")
    if not isinstance(body, str):
        raise ValueError("invalid body")
    if not isinstance(signature, str):
        raise ValueError("invalid signature")
    raw = body.encode("utf-8")
    return parse(raw, signature, max_body=max_body), hashlib.sha256(raw).hexdigest()


__all__ = ["MAX_BODY", "MAX_SIGNATURE", "open_envelope", "parse"]
