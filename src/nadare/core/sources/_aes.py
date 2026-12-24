# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""AES-128 CBC decryption for publisher manifests."""

from __future__ import annotations


def aes128_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """Decrypt ``data`` (a multiple of 16 bytes) with AES-128-CBC. No padding is removed.

    Raises :class:`ValueError` for a key or IV that is not 16 bytes, or data whose
    length is not a multiple of 16.
    """
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes")
    if len(iv) != 16:
        raise ValueError("AES-CBC IV must be 16 bytes")
    if len(data) % 16 != 0:
        raise ValueError("ciphertext length must be a multiple of 16")
    # Here, not at the top: loading it takes time that a start without such a game can save.
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def pkcs7_unpad(data: bytes) -> bytes:
    """Strip PKCS#7 padding; raise :class:`ValueError` when the padding is invalid."""
    if not data:
        raise ValueError("cannot unpad empty data")
    n = data[-1]
    if not 1 <= n <= 16 or n > len(data) or data[-n:] != bytes((n,)) * n:
        raise ValueError("invalid PKCS#7 padding")
    return data[:-n]
