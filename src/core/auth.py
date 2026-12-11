"""Authentication and authorization utilities: Argon2id password hashing, JWT, and refresh tokens."""

import hashlib
import hmac
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import jwt
from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from jwt.exceptions import PyJWTError

from src.core.config import settings

ROLE_HIERARCHY = {"viewer": 1, "operator": 2, "admin": 3}

# OWASP Password Storage Cheat Sheet recommended Argon2id parameters:
# m=19456 KiB (19 MiB), t=2 iterations, p=1 lane, 32-byte key, 16-byte random salt.
ARGON2_MEMORY_COST = 19456
ARGON2_TIME_COST = 2
ARGON2_PARALLELISM = 1
ARGON2_HASH_LEN = 32
ARGON2_SALT_LEN = 16
_EXPECTED_ARGON2_PREFIX = (
    f"$argon2id$v=19$m={ARGON2_MEMORY_COST},t={ARGON2_TIME_COST},p={ARGON2_PARALLELISM}$"
)


def get_password_hash(password: str) -> str:
    """Hash a password using Argon2id and return a standard PHC-encoded string."""
    kdf = Argon2id(
        salt=os.urandom(ARGON2_SALT_LEN),
        length=ARGON2_HASH_LEN,
        iterations=ARGON2_TIME_COST,
        lanes=ARGON2_PARALLELISM,
        memory_cost=ARGON2_MEMORY_COST,
    )
    return kdf.derive_phc_encoded(password.encode("utf-8"))


def _verify_legacy_pbkdf2(plain_password: str, hashed_password: str) -> bool:
    """Verify legacy `salt_hex:key_hex` PBKDF2-HMAC-SHA256 hashes for seamless migration."""
    try:
        salt_hex, key_hex = hashed_password.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        key = bytes.fromhex(key_hex)
        new_key = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt, 100000)
        return hmac.compare_digest(key, new_key)
    except Exception:
        return False


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plaintext password against either an Argon2id PHC hash or legacy PBKDF2 hash."""
    if not hashed_password:
        return False
    if hashed_password.startswith("$argon2id$"):
        try:
            Argon2id.verify_phc_encoded(plain_password.encode("utf-8"), hashed_password)
            return True
        except (InvalidKey, ValueError):
            return False
    return _verify_legacy_pbkdf2(plain_password, hashed_password)


def needs_password_rehash(hashed_password: str) -> bool:
    """Return True if the stored hash uses legacy PBKDF2 or outdated Argon2id parameters."""
    if not hashed_password:
        return True
    return not hashed_password.startswith(_EXPECTED_ARGON2_PREFIX)


def create_access_token(data: Dict[str, Any], expires_delta: Optional[timedelta] = None) -> str:
    """Create a signed short-lived JWT access token."""
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta is not None:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=settings.JWT_EXPIRE_MINUTES)
    to_encode.update(
        {
            "exp": expire,
            "iat": now,
            "jti": str(uuid.uuid4()),
            "type": "access",
        }
    )
    return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> Dict[str, Any]:
    """Decode and validate a JWT access token."""
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except PyJWTError as e:
        raise ValueError(f"Invalid JWT token: {str(e)}") from e

    token_type = payload.get("type")
    if token_type is not None and token_type != "access":
        raise ValueError("Invalid JWT token: unexpected token type")
    return payload


def generate_refresh_token() -> str:
    """Generate a high-entropy opaque refresh token."""
    return secrets.token_urlsafe(48)


def hash_refresh_token(raw_token: str) -> str:
    """Hash a raw refresh token with SHA-256 for secure database storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def has_sufficient_role(user_role: str, required_role: str) -> bool:
    user_level = ROLE_HIERARCHY.get(user_role.lower(), 0)
    required_level = ROLE_HIERARCHY.get(required_role.lower(), 0)
    return user_level >= required_level
