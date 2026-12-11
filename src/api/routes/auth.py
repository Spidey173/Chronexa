"""Authentication, token lifecycle, and RBAC user management endpoints."""

import re
import uuid
from datetime import timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.api.deps import get_optional_current_user, require_role
from src.core.auth import (
    create_access_token,
    generate_refresh_token,
    get_password_hash,
    hash_refresh_token,
    needs_password_rehash,
    verify_password,
)
from src.core.config import settings
from src.db.models import AuditLog, RefreshToken, User, utcnow
from src.db.session import get_db

router = APIRouter()

_EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


def _validate_email_address(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 254 or ".." in cleaned:
        raise ValueError("Invalid email address format")
    local_part = cleaned.split("@", 1)[0] if "@" in cleaned else ""
    if not local_part or len(local_part) > 64 or not _EMAIL_PATTERN.match(cleaned):
        raise ValueError("Invalid email address format")
    return cleaned


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=1, max_length=128)


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=8, max_length=128)
    role: Optional[str] = Field(
        default=None, max_length=32
    )  # Ignored on public registration; all new users start as viewer

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _validate_email_address(v)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Password must not be empty or whitespace")
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters long")
        return v


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    user_id: str
    refresh_token: Optional[str] = None
    expires_in: Optional[int] = None


class RefreshTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(..., min_length=16, max_length=512)


class LogoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: Optional[str] = Field(default=None, min_length=16, max_length=512)
    revoke_all: bool = False


class LogoutResponse(BaseModel):
    status: str = "logged_out"
    revoked_tokens: int


class RoleUpdateRequest(BaseModel):
    role: str = Field(..., min_length=1, max_length=32)


class RoleUpdateResponse(BaseModel):
    user_id: str
    email: str
    role: str


def _as_utc(dt):
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _create_refresh_token_row(
    db: Session, user_id: str, family_id: Optional[str] = None
) -> tuple[str, RefreshToken]:
    raw_refresh = generate_refresh_token()
    now = utcnow()
    row = RefreshToken(
        id=str(uuid.uuid4()),
        user_id=user_id,
        token_hash=hash_refresh_token(raw_refresh),
        family_id=family_id or str(uuid.uuid4()),
        expires_at=now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(row)
    return raw_refresh, row


def _issue_token_pair(
    db: Session, user: User, family_id: Optional[str] = None
) -> tuple[TokenResponse, RefreshToken]:
    access_token = create_access_token(
        {"sub": user.id, "email": user.email, "role": user.role, "tenant_id": user.tenant_id}
    )
    raw_refresh, refresh_row = _create_refresh_token_row(db, user.id, family_id=family_id)
    resp = TokenResponse(
        access_token=access_token,
        token_type="bearer",
        role=user.role,
        user_id=user.id,
        refresh_token=raw_refresh,
        expires_in=settings.JWT_EXPIRE_MINUTES * 60,
    )
    return resp, refresh_row


@router.post("/auth/register", response_model=TokenResponse, tags=["Auth"])
def register_user(req: RegisterRequest, db: Session = Depends(get_db)):
    existing = db.query(User).filter(User.email == req.email).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"User with email '{req.email}' already exists")

    # Always assign lowest-privilege 'viewer' role regardless of client-supplied 'role'.
    # OAuth credentials are never accepted during anonymous public registration.
    assigned_role = "viewer"
    hashed = get_password_hash(req.password)
    user = User(
        id=str(uuid.uuid4()),
        email=req.email,
        hashed_password=hashed,
        role=assigned_role,
        oauth_tokens=None,
    )
    try:
        db.add(user)
        db.flush()
        token_resp, _ = _issue_token_pair(db, user)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=400, detail=f"User with email '{req.email}' already exists"
        ) from exc
    return token_resp


@router.patch("/auth/users/{user_id}/role", response_model=RoleUpdateResponse, tags=["Auth"])
def update_user_role(
    user_id: str,
    req: RoleUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
):
    """Admin-only endpoint to change a user's role, recording an AuditLog entry."""
    if req.role not in ("viewer", "operator", "admin"):
        raise HTTPException(
            status_code=400, detail="Invalid role: must be viewer, operator, or admin"
        )

    target_user = (
        db.query(User).filter(User.id == user_id, User.tenant_id == current_user.tenant_id).first()
    )
    if not target_user:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found")

    old_role = target_user.role
    target_user.role = req.role
    audit = AuditLog(
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        action="role_change",
        resource_type="user",
        resource_id=target_user.id,
        details={
            "old_role": old_role,
            "new_role": req.role,
            "target_email": target_user.email,
        },
    )
    db.add(audit)
    db.commit()
    db.refresh(target_user)

    return RoleUpdateResponse(
        user_id=target_user.id, email=target_user.email, role=target_user.role
    )


@router.post("/auth/token", response_model=TokenResponse, tags=["Auth"])
def login_for_access_token(req: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == req.email).first()
    if (
        not user
        or not user.hashed_password
        or not verify_password(req.password, user.hashed_password)
    ):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    # Transparently upgrade legacy PBKDF2 or outdated Argon2id password hashes on login
    if needs_password_rehash(user.hashed_password):
        user.hashed_password = get_password_hash(req.password)

    token_resp, _ = _issue_token_pair(db, user)
    db.commit()
    return token_resp


@router.post("/auth/refresh", response_model=TokenResponse, tags=["Auth"])
def refresh_access_token(req: RefreshTokenRequest, db: Session = Depends(get_db)):
    """Rotate a valid refresh token atomically and revoke the family if reuse is detected."""
    token_hash = hash_refresh_token(req.refresh_token)
    stored = db.query(RefreshToken).filter(RefreshToken.token_hash == token_hash).first()
    if not stored:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    now = utcnow()
    user = db.query(User).filter(User.id == stored.user_id).first()
    tenant_id = user.tenant_id if user is not None else "default"

    if _as_utc(stored.expires_at) <= now:
        db.query(RefreshToken).filter(
            RefreshToken.id == stored.id,
            RefreshToken.revoked_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)
        db.commit()
        raise HTTPException(status_code=401, detail="Refresh token has expired")

    # Atomically claim this refresh token so concurrent replays cannot rotate it twice
    claimed = (
        db.query(RefreshToken)
        .filter(
            RefreshToken.id == stored.id,
            RefreshToken.revoked_at.is_(None),
        )
        .update({"revoked_at": now}, synchronize_session=False)
    )
    if claimed != 1:
        # Refresh token reuse detected (including concurrent replay): revoke entire family
        db.query(RefreshToken).filter(
            RefreshToken.family_id == stored.family_id,
            RefreshToken.revoked_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)
        db.add(
            AuditLog(
                tenant_id=tenant_id,
                user_id=stored.user_id,
                action="refresh_token_reuse_detected",
                resource_type="refresh_token",
                resource_id=stored.id,
                details={"family_id": stored.family_id},
            )
        )
        db.commit()
        raise HTTPException(
            status_code=401,
            detail="Refresh token reuse detected; session family revoked. Please log in again.",
        )

    if not user:
        db.commit()
        raise HTTPException(status_code=401, detail="User associated with refresh token not found")

    token_resp, new_row = _issue_token_pair(db, user, family_id=stored.family_id)
    db.flush()
    db.query(RefreshToken).filter(RefreshToken.id == stored.id).update(
        {"replaced_by_id": new_row.id}, synchronize_session=False
    )
    db.commit()
    return token_resp


@router.post("/auth/logout", response_model=LogoutResponse, tags=["Auth"])
def logout_user(
    req: LogoutRequest,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    """Revoke the provided refresh token family and/or all refresh tokens for the authenticated user."""
    now = utcnow()
    revoked_count = 0

    if req.refresh_token:
        token_hash = hash_refresh_token(req.refresh_token)
        stored = db.query(RefreshToken).filter(RefreshToken.token_hash == token_hash).first()
        if stored:
            revoked_count += (
                db.query(RefreshToken)
                .filter(
                    RefreshToken.family_id == stored.family_id,
                    RefreshToken.revoked_at.is_(None),
                )
                .update({"revoked_at": now}, synchronize_session=False)
            )

    if req.revoke_all:
        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Bearer authentication required to revoke all sessions",
                headers={"WWW-Authenticate": "Bearer"},
            )
        revoked_count += (
            db.query(RefreshToken)
            .filter(
                RefreshToken.user_id == current_user.id,
                RefreshToken.revoked_at.is_(None),
            )
            .update({"revoked_at": now}, synchronize_session=False)
        )

    if not req.refresh_token and not req.revoke_all:
        raise HTTPException(
            status_code=400,
            detail="Provide 'refresh_token' or set 'revoke_all=true' with a Bearer token",
        )

    if current_user is not None:
        db.add(
            AuditLog(
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                action="logout",
                resource_type="user",
                resource_id=current_user.id,
                details={"revoked_tokens": revoked_count, "revoke_all": req.revoke_all},
            )
        )
    db.commit()
    return LogoutResponse(status="logged_out", revoked_tokens=revoked_count)
