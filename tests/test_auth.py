"""Unit and endpoint tests for JWT authentication (valid, expired, malformed, invalid signature)."""

from datetime import timedelta
import uuid

import jwt
import pytest

from src.core.auth import create_access_token, decode_access_token, get_password_hash
from src.core.config import settings
from src.db.models import User
from src.db.session import SessionLocal


def test_jwt_create_and_decode_valid_token():
    token = create_access_token(
        {"sub": "user-123", "email": "alice@chronexa.test", "role": "operator"}
    )
    assert isinstance(token, str)

    payload = decode_access_token(token)
    assert payload["sub"] == "user-123"
    assert payload["email"] == "alice@chronexa.test"
    assert payload["role"] == "operator"
    assert "exp" in payload
    assert "iat" in payload


def test_jwt_expired_token_rejected():
    token = create_access_token(
        {"sub": "user-123", "email": "alice@chronexa.test", "role": "viewer"},
        expires_delta=timedelta(seconds=-30),
    )
    with pytest.raises(ValueError, match="Invalid JWT token"):
        decode_access_token(token)


def test_jwt_malformed_token_rejected():
    for bad_token in ("", "not-a-jwt", "header.payload", "invalid.jwt.parts.extra"):
        with pytest.raises(ValueError, match="Invalid JWT token"):
            decode_access_token(bad_token)


def test_jwt_invalid_signature_rejected():
    forged = jwt.encode(
        {"sub": "user-123", "role": "admin"},
        "completely-wrong-secret-key-for-signing",
        algorithm=settings.JWT_ALGORITHM,
    )
    with pytest.raises(ValueError, match="Invalid JWT token"):
        decode_access_token(forged)


def test_jwt_alg_none_rejected():
    unsigned = jwt.encode({"sub": "user-123", "role": "admin"}, key="", algorithm="none")
    with pytest.raises(ValueError, match="Invalid JWT token"):
        decode_access_token(unsigned)


def test_api_rejects_expired_and_forged_tokens(client):
    db = SessionLocal()
    try:
        user = User(
            id=str(uuid.uuid4()),
            email=f"jwt_test_{uuid.uuid4().hex[:6]}@chronexa.test",
            hashed_password=get_password_hash("password123"),
            role="viewer",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    finally:
        db.close()

    expired = create_access_token(
        {"sub": user.id, "email": user.email, "role": user.role},
        expires_delta=timedelta(seconds=-10),
    )
    res_exp = client.post(
        "/actions/propose",
        json={"command": "Open Figma"},
        headers={"Authorization": f"Bearer {expired}"},
    )
    assert res_exp.status_code == 401

    forged = jwt.encode(
        {"sub": user.id, "email": user.email, "role": user.role},
        "wrong-signing-key-at-least-32-bytes-long",
        algorithm=settings.JWT_ALGORITHM,
    )
    res_forged = client.post(
        "/actions/propose",
        json={"command": "Open Figma"},
        headers={"Authorization": f"Bearer {forged}"},
    )
    assert res_forged.status_code == 401
