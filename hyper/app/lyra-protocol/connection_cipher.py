"""Original D2D connection cipher, recovered at 0xc20108 / 0xc20298.

The wire blob is raw IV12 || AES-GCM ciphertext || tag16, with no AAD.
The native BufferData's 32-byte headroom is not part of that wire blob.
For the AccountPair completion path both directions use result.session_key.
"""
from __future__ import annotations

import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


MAX_CONNECTION_BYTES = 64 * 1024 * 1024
ENCRYPTED_CONTROL_TYPES = frozenset({1, 2, 3, 7})


class ConnectionCipherError(ValueError):
    """Categorical error; never includes key, ciphertext or plaintext data."""


def _key(value):
    if not isinstance(value, bytes) or len(value) != 32:
        raise ConnectionCipherError("connection_key_must_be_32_bytes")
    return value


def encrypt_connection(key, plaintext, *, nonce=None):
    """Encrypt the serialized logical control frame or user payload bytes.

    Production callers omit nonce to get a fresh random 96-bit IV. Explicit
    nonces exist for deterministic vectors and must not be reused with a key.
    """
    _key(key)
    if not isinstance(plaintext, bytes) or not 0 < len(plaintext) <= MAX_CONNECTION_BYTES:
        raise ConnectionCipherError("invalid_plaintext_length")
    if nonce is None:
        nonce = secrets.token_bytes(12)
    if not isinstance(nonce, bytes) or len(nonce) != 12:
        raise ConnectionCipherError("nonce_must_be_12_bytes")
    return nonce + AESGCM(key).encrypt(nonce, plaintext, None)


def decrypt_connection(key, ciphertext):
    _key(key)
    # Native decrypt likewise requires more than its 28-byte IV/tag overhead.
    if not isinstance(ciphertext, bytes) or not 28 < len(ciphertext) <= MAX_CONNECTION_BYTES + 28:
        raise ConnectionCipherError("invalid_ciphertext_length")
    try:
        return AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], None)
    except InvalidTag as error:
        raise ConnectionCipherError("connection_authentication_failed") from error


class ConnectionCipher:
    """Directional keys, equal on the recovered fresh AccountPair path."""

    def __init__(self, encrypt_key, decrypt_key=None):
        self._encrypt_key = _key(encrypt_key)
        self._decrypt_key = _key(encrypt_key if decrypt_key is None else decrypt_key)

    def encrypt(self, plaintext):
        return encrypt_connection(self._encrypt_key, plaintext)

    def decrypt(self, ciphertext):
        return decrypt_connection(self._decrypt_key, ciphertext)
