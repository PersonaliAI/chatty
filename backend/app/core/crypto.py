"""Symmetric encryption for sensitive values stored at rest (OAuth tokens,
BYOK LLM keys, omnichannel/WAHA secrets).

Encrypts new values with authenticated AES-256-GCM using a versioned prefix:
    v2:<base64url(nonce_12B || ciphertext_and_16B_tag)>
with a 32-byte key derived via SHA-256 from ``BYOK_ENCRYPTION_KEY``.

Fails closed when ``BYOK_ENCRYPTION_KEY`` is missing — there is no hardcoded or
public-key fallback.

``decrypt_secret()`` supports zero-downtime key rotation via optional
comma-separated ``BYOK_ENCRYPTION_PREVIOUS_KEYS``:
  * ``v2:`` tokens are decrypted with AES-256-GCM; tampered or corrupted
    ``v2:`` payloads ALWAYS raise ``ValueError`` (never passed through).
  * Legacy Fernet (``gAAAA``) tokens are transparently decrypted via ``Fernet``
    across current and previous keys; tampered/corrupted tokens raise ``ValueError``.
  * Legacy plaintext rows (neither ``v2:`` nor ``gAAAA`` prefix) are passed
    through unchanged so unmigrated records continue working until re-saved.
"""
from __future__ import annotations

import base64
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

V2_PREFIX = "v2:"
LEGACY_FERNET_PREFIX = "gAAAA"
_AES_GCM_NONCE_BYTES = 12
_AES_GCM_TAG_BYTES = 16


def _get_primary_key_raw() -> str:
    key = os.environ.get("BYOK_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("BYOK_ENCRYPTION_KEY must be set")
    return key


def _all_raw_keys() -> list[str]:
    """Return primary key followed by any rotated previous keys."""
    keys = [_get_primary_key_raw()]
    raw_prev = os.environ.get("BYOK_ENCRYPTION_PREVIOUS_KEYS", "")
    for item in raw_prev.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    return keys


def _derive_aes_key(raw_key: str) -> bytes:
    """Derive a 32-byte (256-bit) AES key from the configured secret material."""
    return hashlib.sha256(raw_key.encode("utf-8")).digest()


def _fernet_for_key(raw_key: str) -> Fernet:
    """Construct a Fernet cipher for legacy token decryption.

    Accepts either a native 32-byte urlsafe-base64 Fernet key or an arbitrary
    passphrase (derived via SHA-256 -> urlsafe_b64encode).
    """
    try:
        return Fernet(raw_key.encode("utf-8"))
    except (ValueError, TypeError):
        derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode("utf-8")).digest())
        return Fernet(derived)


def is_encrypted_secret(value: str) -> bool:
    """Return True if ``value`` carries a recognized encrypted envelope prefix."""
    return bool(value) and (
        value.startswith(V2_PREFIX) or value.startswith(LEGACY_FERNET_PREFIX)
    )


def encrypt_secret(raw: str) -> str:
    """Encrypt ``raw`` using authenticated AES-256-GCM with the versioned v2 envelope."""
    aes_key = _derive_aes_key(_get_primary_key_raw())
    nonce = os.urandom(_AES_GCM_NONCE_BYTES)
    ciphertext = AESGCM(aes_key).encrypt(nonce, raw.encode("utf-8"), None)
    encoded = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return f"{V2_PREFIX}{encoded}"


def decrypt_secret(value: str) -> str:
    """Decrypt a v2 AES-256-GCM or legacy Fernet secret.

    * ``v2:`` payloads are authenticated with AES-256-GCM; corruption or
      tampering raises ``ValueError``.
    * ``gAAAA`` payloads are decrypted via legacy ``Fernet`` (checking
      ``BYOK_ENCRYPTION_KEY`` and optional ``BYOK_ENCRYPTION_PREVIOUS_KEYS``);
      corruption or wrong keys raise ``ValueError``.
    * Values without either prefix are treated as legacy plaintext and returned
      unchanged.
    """
    if not value:
        return value

    if value.startswith(V2_PREFIX):
        payload_b64 = value[len(V2_PREFIX):]
        # Restore standard base64url padding if omitted
        padding = "=" * (-len(payload_b64) % 4)
        try:
            raw_bytes = base64.urlsafe_b64decode((payload_b64 + padding).encode("ascii"))
        except Exception as exc:
            raise ValueError("Corrupted encrypted secret: invalid base64url encoding") from exc
        if len(raw_bytes) < _AES_GCM_NONCE_BYTES + _AES_GCM_TAG_BYTES:
            raise ValueError("Corrupted encrypted secret: payload too short")

        nonce = raw_bytes[:_AES_GCM_NONCE_BYTES]
        ciphertext = raw_bytes[_AES_GCM_NONCE_BYTES:]
        for raw_key in _all_raw_keys():
            try:
                plaintext = AESGCM(_derive_aes_key(raw_key)).decrypt(nonce, ciphertext, None)
                return plaintext.decode("utf-8")
            except InvalidTag:
                continue
        raise ValueError("Failed to decrypt v2 secret: invalid key or tampered ciphertext")

    if value.startswith(LEGACY_FERNET_PREFIX):
        token_bytes = value.encode("utf-8")
        for raw_key in _all_raw_keys():
            try:
                return _fernet_for_key(raw_key).decrypt(token_bytes).decode("utf-8")
            except InvalidToken:
                continue
        raise ValueError("Failed to decrypt legacy Fernet secret: invalid key or tampered token")

    # Legacy plaintext row or already-decrypted value
    return value
