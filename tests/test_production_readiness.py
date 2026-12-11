"""Production-readiness tests covering:
- CHRONEXA_OFFLINE boolean configuration parsing (0, 1, false, true, yes, no, default)
- Alembic migrations synchronization against SQLAlchemy Base.metadata on a fresh DB
- Production JWT_SECRET_KEY startup validation
- Registration input validation (email format, password length, empty password)
- OAuth token security boundaries and Fernet encryption at rest
"""

import secrets
import sqlite3
import uuid
import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from cryptography.fernet import Fernet

from src.core.config import (
    DEFAULT_DEV_JWT_SECRET,
    ROOT_DIR,
    Settings,
    is_offline_mode,
    validate_production_security,
)
from src.core.crypto import decrypt_oauth_tokens, encrypt_oauth_tokens
from src.core.llm_client import LLMClient
from src.db.models import AuditLog, Base, User
from src.db.session import SessionLocal


# ===========================================================================
# 1. CHRONEXA_OFFLINE Boolean Configuration Tests
# ===========================================================================
@pytest.mark.parametrize(
    "raw_value,expected",
    [
        ("0", False),
        ("1", True),
        ("false", False),
        ("FALSE", False),
        ("true", True),
        ("TRUE", True),
        ("no", False),
        ("yes", True),
    ],
)
def test_chronexa_offline_boolean_parsing(monkeypatch, raw_value, expected):
    monkeypatch.setenv("CHRONEXA_OFFLINE", raw_value)
    cfg = Settings(_env_file=None)
    assert isinstance(cfg.CHRONEXA_OFFLINE, bool)
    assert cfg.CHRONEXA_OFFLINE is expected
    assert is_offline_mode() is expected


def test_chronexa_offline_default_is_false(monkeypatch):
    monkeypatch.delenv("CHRONEXA_OFFLINE", raising=False)
    cfg = Settings(_env_file=None)
    assert cfg.CHRONEXA_OFFLINE is False


def test_llm_client_respects_boolean_offline_mode(monkeypatch):
    monkeypatch.setenv("CHRONEXA_OFFLINE", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-real-looking-key-123456")
    client_offline = LLMClient()
    assert client_offline.provider == "none"

    monkeypatch.setenv("CHRONEXA_OFFLINE", "0")
    client_online = LLMClient()
    assert client_online.provider == "openai"


# ===========================================================================
# 2. Alembic Migration Synchronization Tests
# ===========================================================================
def test_alembic_upgrade_head_creates_all_five_model_tables(tmp_path):
    db_file = tmp_path / "fresh_alembic.db"
    db_url = f"sqlite:///{db_file}"

    alembic_cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    alembic_command.upgrade(alembic_cfg, "head")

    conn = sqlite3.connect(str(db_file))
    try:
        migrated_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name != 'alembic_version'"
            ).fetchall()
        }
    finally:
        conn.close()

    expected_tables = set(Base.metadata.tables.keys())
    assert expected_tables == {
        "tenants",
        "users",
        "action_proposals",
        "audit_log",
        "rate_limit_records",
        "action_executions",
        "refresh_tokens",
        "memory_units",
        "ingestion_jobs",
    }
    assert migrated_tables == expected_tables

    # Verify clean downgrade to base
    alembic_command.downgrade(alembic_cfg, "base")
    conn = sqlite3.connect(str(db_file))
    try:
        remaining = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name != 'alembic_version'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert remaining == set()


# ===========================================================================
# 3. Production Secret Validation Tests
# ===========================================================================
@pytest.mark.parametrize(
    "bad_secret",
    [
        "",
        "   ",
        DEFAULT_DEV_JWT_SECRET,
        "change_this_to_a_secure_random_secret_in_production",
        "my-insecure-secret-key-with-more-than-32-characters",
        "short-secret-12345",
    ],
)
def test_production_startup_rejects_insecure_jwt_secret(bad_secret):
    cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        JWT_SECRET_KEY=bad_secret,
    )
    with pytest.raises(RuntimeError) as exc_info:
        validate_production_security(cfg)
    msg = str(exc_info.value)
    assert "JWT_SECRET_KEY" in msg
    # Never expose the secret value in exception text
    if bad_secret.strip():
        assert bad_secret.strip() not in msg


def test_production_startup_accepts_strong_random_jwt_secret():
    strong_secret = secrets.token_urlsafe(48)
    cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        JWT_SECRET_KEY=strong_secret,
    )
    validate_production_security(cfg)


def test_development_startup_allows_dev_default_secret():
    cfg = Settings(
        _env_file=None,
        ENVIRONMENT="development",
        JWT_SECRET_KEY=DEFAULT_DEV_JWT_SECRET,
    )
    validate_production_security(cfg)


# ===========================================================================
# 4. Registration Validation Tests
# ===========================================================================
@pytest.mark.parametrize(
    "bad_email",
    [
        "",
        "not-an-email",
        "missing-domain@",
        "@missing-local.com",
        "bad..dots@example.com",
        "spaces in@example.com",
        "user@localhost",
    ],
)
def test_register_rejects_invalid_email(client, bad_email):
    res = client.post(
        "/auth/register",
        json={"email": bad_email, "password": "validpassword123"},
    )
    assert res.status_code == 400


@pytest.mark.parametrize(
    "bad_password",
    [
        "",
        "       ",
        "short",
        "1234567",
    ],
)
def test_register_rejects_empty_or_short_password(client, bad_password):
    email = f"pwtest_{uuid.uuid4().hex[:6]}@chronexa.test"
    res = client.post(
        "/auth/register",
        json={"email": email, "password": bad_password},
    )
    assert res.status_code == 400


def test_register_valid_user_succeeds(client):
    email = f"valid_{uuid.uuid4().hex[:6]}@chronexa.test"
    res = client.post(
        "/auth/register",
        json={"email": email, "password": "strongpassword123"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["access_token"]
    assert body["role"] == "viewer"
    assert body["user_id"]


# ===========================================================================
# 5. OAuth Token Security & Authorization Tests
# ===========================================================================
def test_public_registration_rejects_oauth_tokens_injection(client):
    email = f"oauth_inj_{uuid.uuid4().hex[:6]}@chronexa.test"
    res = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "strongpassword123",
            "oauth_tokens": {"slack_token": "xoxb-injected-secret"},
        },
    )
    assert res.status_code == 400


def test_unauthenticated_oauth_token_update_rejected(client):
    res = client.put(
        "/auth/me/oauth-tokens",
        json={"oauth_tokens": {"slack_token": "xoxb-unauth"}},
    )
    assert res.status_code == 401


def test_authenticated_oauth_token_linking_encrypts_at_rest_and_never_logs_secret(
    client, monkeypatch
):
    from src.core.config import settings

    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "OAUTH_ENCRYPTION_KEY", fernet_key)

    email = f"oauth_enc_{uuid.uuid4().hex[:6]}@chronexa.test"
    reg = client.post(
        "/auth/register",
        json={"email": email, "password": "strongpassword123"},
    )
    assert reg.status_code == 200
    token = reg.json()["access_token"]
    user_id = reg.json()["user_id"]
    headers = {"Authorization": f"Bearer {token}"}

    secret_slack = "xoxb-super-secret-oauth-token-99999"
    res = client.put(
        "/auth/me/oauth-tokens",
        json={"oauth_tokens": {"slack_token": secret_slack}},
        headers=headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["encrypted_at_rest"] is True
    assert body["linked_providers"] == ["slack_token"]

    db = SessionLocal()
    try:
        db_user = db.query(User).filter(User.id == user_id).first()
        assert db_user is not None
        assert db_user.oauth_tokens is not None
        assert db_user.oauth_tokens.get("_encrypted") is True
        # Raw secret must not be stored in plaintext
        assert secret_slack not in str(db_user.oauth_tokens)
        # Round-trip decryption recovers exact token
        decrypted = decrypt_oauth_tokens(db_user.oauth_tokens, encryption_key=fernet_key)
        assert decrypted == {"slack_token": secret_slack}

        # Audit log must record provider key names only, never the secret token
        audit = (
            db.query(AuditLog)
            .filter(
                AuditLog.resource_id == user_id,
                AuditLog.action == "oauth_tokens_update",
            )
            .first()
        )
        assert audit is not None
        assert secret_slack not in str(audit.details)
    finally:
        db.close()

    # Revoke tokens
    rev = client.delete("/auth/me/oauth-tokens", headers=headers)
    assert rev.status_code == 200
    assert rev.json()["linked_providers"] == []


def test_production_oauth_token_linking_requires_encryption_key(client, monkeypatch):
    from src.core.config import settings

    email = f"oauth_prod_{uuid.uuid4().hex[:6]}@chronexa.test"
    reg = client.post(
        "/auth/register",
        json={"email": email, "password": "strongpassword123"},
    )
    assert reg.status_code == 200
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "OAUTH_ENCRYPTION_KEY", None)

    res = client.put(
        "/auth/me/oauth-tokens",
        json={"oauth_tokens": {"slack_token": "xoxb-prod-test"}},
        headers=headers,
    )
    assert res.status_code == 503


def test_oauth_crypto_roundtrip_and_tamper_detection():
    key = Fernet.generate_key().decode("ascii")
    payload = {"gmail_token": "ya29.test-token"}
    enc = encrypt_oauth_tokens(payload, encryption_key=key)
    assert enc["_encrypted"] is True
    assert decrypt_oauth_tokens(enc, encryption_key=key) == payload

    wrong_key = Fernet.generate_key().decode("ascii")
    with pytest.raises(RuntimeError):
        decrypt_oauth_tokens(enc, encryption_key=wrong_key)
