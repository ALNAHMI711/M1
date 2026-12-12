"""AES-256-GCM for service secrets, bound to their purpose by associated data."""
from __future__ import annotations

import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .testnet_settings import load_master_key


def seal(value: str, *, purpose: str) -> tuple[bytes, bytes]:
    if not value or len(value) > 4096 or "\x00" in value:
        raise ValueError("invalid_secret_value")
    nonce = secrets.token_bytes(12)
    return AESGCM(load_master_key()).encrypt(nonce, value.encode(), f"m1:{purpose}".encode()), nonce


def unseal(ciphertext: bytes, nonce: bytes, *, purpose: str) -> str:
    try:
        return AESGCM(load_master_key()).decrypt(nonce, ciphertext, f"m1:{purpose}".encode()).decode()
    except (InvalidTag, ValueError):
        raise RuntimeError("secret_decryption_failed") from None
