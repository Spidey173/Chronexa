"""Authenticated encryption helpers for OAuth credentials stored at rest."""

import json
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken

from src.core.config import settings


def _get_fernet(encryption_key: Optional[str] = None) -> Fernet:
    key = (encryption_key if encryption_key is not None else settings.OAUTH_ENCRYPTION_KEY) or ""
    key = key.strip()
    if not key:
        raise RuntimeError(
            "OAUTH_ENCRYPTION_KEY is not configured. Generate a Fernet key with: "
            "python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
        )
    try:
        return Fernet(key.encode("ascii"))
    except Exception as exc:
        raise RuntimeError(
            "OAUTH_ENCRYPTION_KEY is not a valid Fernet key (must be 32 url-safe base64-encoded bytes)."
        ) from exc


def encrypt_oauth_tokens(
    tokens: Dict[str, Any],
    encryption_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Encrypt an OAuth token payload using Fernet authenticated encryption."""
    fernet = _get_fernet(encryption_key)
    serialized = json.dumps(tokens, separators=(",", ":")).encode("utf-8")
    ciphertext = fernet.encrypt(serialized).decode("ascii")
    return {
        "_encrypted": True,
        "v": 1,
        "ciphertext": ciphertext,
    }


def decrypt_oauth_tokens(
    stored: Optional[Dict[str, Any]],
    encryption_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Decrypt a stored OAuth token envelope, or return legacy plain dicts in dev/test."""
    if stored is None:
        return None
    if not isinstance(stored, dict):
        raise RuntimeError("Stored OAuth token payload has an unexpected type.")
    if not stored.get("_encrypted"):
        return stored

    ciphertext = stored.get("ciphertext")
    if not isinstance(ciphertext, str) or not ciphertext:
        raise RuntimeError("Encrypted OAuth token envelope is malformed.")

    fernet = _get_fernet(encryption_key)
    try:
        plaintext = fernet.decrypt(ciphertext.encode("ascii"))
        parsed = json.loads(plaintext.decode("utf-8"))
    except InvalidToken as exc:
        raise RuntimeError(
            "Failed to decrypt stored OAuth tokens: invalid encryption key or corrupted payload."
        ) from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Decrypted OAuth token payload must be a JSON object.")
    return parsed
