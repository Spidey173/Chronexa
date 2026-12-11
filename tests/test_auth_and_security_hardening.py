"""Tests for Phase 4: Argon2id password hashing, PBKDF2 migration, refresh tokens, dev secret, and streaming body limits."""

import asyncio
from datetime import timedelta
import hashlib
import json
import os
import uuid

import jwt
import pytest

from src.api.app import MAX_REQUEST_BODY_BYTES, RequestBodyLimitMiddleware
from src.core.auth import (
    create_access_token,
    decode_access_token,
    get_password_hash,
    hash_refresh_token,
    needs_password_rehash,
    verify_password,
)
from src.core.config import DEFAULT_DEV_JWT_SECRET, Settings, settings, validate_production_security
from src.db.models import AuditLog, RefreshToken, User, utcnow
from src.db.session import SessionLocal


def _legacy_pbkdf2_hash(password: str) -> str:
    salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100000)
    return salt.hex() + ":" + key.hex()


# ---------------------------------------------------------------------------
# 1. Argon2id Password Hashing & Transparent PBKDF2 Migration
# ---------------------------------------------------------------------------


def test_argon2id_hash_and_verify():
    pw = "SuperSecurePassphrase!2026"
    hashed = get_password_hash(pw)
    assert hashed.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    assert verify_password(pw, hashed) is True
    assert verify_password("wrong-password", hashed) is False
    assert needs_password_rehash(hashed) is False


def test_legacy_pbkdf2_verification_and_rehash_flag():
    pw = "LegacyUserPass123!"
    legacy = _legacy_pbkdf2_hash(pw)
    assert ":" in legacy and not legacy.startswith("$argon2id$")
    assert verify_password(pw, legacy) is True
    assert verify_password("wrong", legacy) is False
    assert needs_password_rehash(legacy) is True


def test_login_transparently_migrates_legacy_pbkdf2_to_argon2id(client):
    email = f"legacy_{uuid.uuid4().hex[:8]}@chronexa.test"
    pw = "LegacyPassword99!"
    legacy_hash = _legacy_pbkdf2_hash(pw)

    db = SessionLocal()
    try:
        user = User(
            id=str(uuid.uuid4()),
            email=email,
            hashed_password=legacy_hash,
            role="viewer",
        )
        db.add(user)
        db.commit()
        user_id = user.id
    finally:
        db.close()

    # Wrong password must fail without modifying hash
    bad = client.post("/auth/token", json={"email": email, "password": "wrong-password"})
    assert bad.status_code == 401

    # Correct password succeeds and upgrades hash in DB to Argon2id
    ok = client.post("/auth/token", json={"email": email, "password": pw})
    assert ok.status_code == 200
    assert ok.json()["access_token"]
    assert ok.json()["refresh_token"]

    db = SessionLocal()
    try:
        upgraded = db.query(User).filter(User.id == user_id).first()
        assert upgraded is not None
        assert upgraded.hashed_password is not None
        assert upgraded.hashed_password.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
        assert verify_password(pw, upgraded.hashed_password) is True
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. JWT Lifecycle, Refresh Rotation, Reuse Detection & Logout
# ---------------------------------------------------------------------------


def test_short_lived_access_token_and_type_validation():
    token = create_access_token({"sub": "u-1", "role": "viewer"})
    payload = decode_access_token(token)
    assert payload["type"] == "access"
    assert "jti" in payload

    non_access = jwt.encode(
        {"sub": "u-1", "type": "refresh"},
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    with pytest.raises(ValueError, match="unexpected token type"):
        decode_access_token(non_access)


def test_refresh_token_rotation_and_reuse_detection(client):
    email = f"refresh_{uuid.uuid4().hex[:8]}@chronexa.test"
    reg = client.post("/auth/register", json={"email": email, "password": "StrongPassword123!"})
    assert reg.status_code == 200
    body = reg.json()
    refresh_1 = body["refresh_token"]
    assert refresh_1

    # Raw refresh token must never be stored in plaintext; only its SHA-256 hash
    db = SessionLocal()
    try:
        row_1 = (
            db.query(RefreshToken)
            .filter(RefreshToken.token_hash == hash_refresh_token(refresh_1))
            .first()
        )
        assert row_1 is not None
        assert row_1.token_hash != refresh_1
        assert row_1.revoked_at is None
        family_id = row_1.family_id
    finally:
        db.close()

    # Rotate refresh_1 -> refresh_2
    r_rot = client.post("/auth/refresh", json={"refresh_token": refresh_1})
    assert r_rot.status_code == 200
    refresh_2 = r_rot.json()["refresh_token"]
    assert refresh_2 and refresh_2 != refresh_1

    # Replaying already-rotated refresh_1 triggers reuse detection and revokes entire family
    r_reuse = client.post("/auth/refresh", json={"refresh_token": refresh_1})
    assert r_reuse.status_code == 401

    # Even the previously valid refresh_2 in the same family is now revoked
    r_after = client.post("/auth/refresh", json={"refresh_token": refresh_2})
    assert r_after.status_code == 401

    db = SessionLocal()
    try:
        audit = (
            db.query(AuditLog)
            .filter(AuditLog.action == "refresh_token_reuse_detected")
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert audit is not None
        assert audit.details is not None
        assert audit.details.get("family_id") == family_id
    finally:
        db.close()


def test_expired_refresh_token_rejected(client):
    email = f"expref_{uuid.uuid4().hex[:8]}@chronexa.test"
    reg = client.post("/auth/register", json={"email": email, "password": "StrongPassword123!"})
    assert reg.status_code == 200
    raw_refresh = reg.json()["refresh_token"]

    db = SessionLocal()
    try:
        row = (
            db.query(RefreshToken)
            .filter(RefreshToken.token_hash == hash_refresh_token(raw_refresh))
            .first()
        )
        assert row is not None
        row.expires_at = utcnow() - timedelta(minutes=5)
        db.commit()
    finally:
        db.close()

    res = client.post("/auth/refresh", json={"refresh_token": raw_refresh})
    assert res.status_code == 401


def test_logout_revokes_refresh_token_and_all_sessions(client):
    email = f"logout_{uuid.uuid4().hex[:8]}@chronexa.test"
    pw = "StrongPassword123!"
    reg = client.post("/auth/register", json={"email": email, "password": pw})
    assert reg.status_code == 200
    r1 = reg.json()["refresh_token"]

    # Second login creates a second session family
    login2 = client.post("/auth/token", json={"email": email, "password": pw})
    assert login2.status_code == 200
    access2 = login2.json()["access_token"]
    r2 = login2.json()["refresh_token"]

    # Logout session 1 via refresh token
    out1 = client.post("/auth/logout", json={"refresh_token": r1})
    assert out1.status_code == 200
    assert out1.json()["revoked_tokens"] >= 1
    assert client.post("/auth/refresh", json={"refresh_token": r1}).status_code == 401

    # Session 2 is still valid until revoke_all
    out_all = client.post(
        "/auth/logout",
        json={"revoke_all": True},
        headers={"Authorization": f"Bearer {access2}"},
    )
    assert out_all.status_code == 200
    assert out_all.json()["revoked_tokens"] >= 1
    assert client.post("/auth/refresh", json={"refresh_token": r2}).status_code == 401


# ---------------------------------------------------------------------------
# 3. Ephemeral Development JWT Secret (No Static Hardcoded Fallback)
# ---------------------------------------------------------------------------


def test_dev_secret_is_ephemeral_random_and_not_hardcoded(monkeypatch):
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    cfg1 = Settings(_env_file=None, ENVIRONMENT="development")
    cfg2 = Settings(_env_file=None, ENVIRONMENT="development")
    assert cfg1.JWT_SECRET_KEY != DEFAULT_DEV_JWT_SECRET
    assert len(cfg1.JWT_SECRET_KEY) >= 48
    assert cfg1.JWT_SECRET_KEY != cfg2.JWT_SECRET_KEY


def test_prod_unset_jwt_secret_blocked(monkeypatch):
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    cfg = Settings(_env_file=None, ENVIRONMENT="production")
    assert cfg.JWT_SECRET_KEY == ""
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        validate_production_security(cfg)


# ---------------------------------------------------------------------------
# 4. Streaming 64 KB HTTP Request Body Limit Middleware
# ---------------------------------------------------------------------------


def test_streaming_chunked_oversized_body_rejected_with_413_without_full_buffer():
    """Verify ASGI middleware aborts chunked requests lacking Content-Length as soon as limit is exceeded."""
    chunks_consumed = 0

    async def dummy_app(scope, receive, send):
        # Simulate reading request body stream
        while True:
            msg = await receive()
            if not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = RequestBodyLimitMiddleware(dummy_app, max_body_bytes=1024)

    async def fake_receive():
        nonlocal chunks_consumed
        chunks_consumed += 1
        # Send 512-byte chunks with NO Content-Length header; 3rd chunk crosses 1024 bytes
        return {"type": "http.request", "body": b"a" * 512, "more_body": chunks_consumed < 100}

    sent_messages = []

    async def fake_send(msg):
        sent_messages.append(msg)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/query",
        "headers": [(b"transfer-encoding", b"chunked")],
    }
    asyncio.run(middleware(scope, fake_receive, fake_send))

    assert sent_messages[0]["status"] == 413
    # Stopped immediately on chunk #3 (1536 > 1024) without buffering all 100 chunks
    assert chunks_consumed == 3


def test_streaming_chunked_normal_body_succeeds():
    async def echo_app(scope, receive, send):
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    middleware = RequestBodyLimitMiddleware(echo_app, max_body_bytes=MAX_REQUEST_BODY_BYTES)
    payload = json.dumps({"query": "hello world"}).encode("utf-8")
    parts = [payload[:5], payload[5:]]
    idx = 0

    async def fake_receive():
        nonlocal idx
        chunk = parts[idx]
        idx += 1
        return {"type": "http.request", "body": chunk, "more_body": idx < len(parts)}

    sent = []

    async def fake_send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/query",
        "headers": [(b"transfer-encoding", b"chunked")],
    }
    asyncio.run(middleware(scope, fake_receive, fake_send))
    assert sent[0]["status"] == 200
    assert sent[1]["body"] == payload


def test_http_client_chunked_oversized_body_returns_413(client):
    def _oversized_stream():
        for _ in range(10):
            yield b"x" * 10_000  # 100 KB total without Content-Length

    res = client.post(
        "/query",
        content=_oversized_stream(),
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 413
