"""Per-user OAuth credential linking and revocation endpoints."""

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from src.api.deps import get_current_user
from src.core.config import settings
from src.core.crypto import encrypt_oauth_tokens
from src.db.models import AuditLog, User
from src.db.session import get_db

logger = logging.getLogger(__name__)
router = APIRouter()

ALLOWED_OAUTH_TOKEN_KEYS = {
    "slack_token",
    "slack_access_token",
    "slack_credentials",
    "gmail_token",
    "gmail_access_token",
    "gmail_credentials",
    "calendar_token",
    "calendar_access_token",
    "calendar_credentials",
    "access_token",
    "token",
}


class OAuthTokensUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    oauth_tokens: Dict[str, Any] = Field(...)

    @field_validator("oauth_tokens")
    @classmethod
    def validate_oauth_tokens(cls, v: Dict[str, Any]) -> Dict[str, Any]:
        if not v:
            raise ValueError("oauth_tokens must contain at least one provider credential")
        unknown = set(v.keys()) - ALLOWED_OAUTH_TOKEN_KEYS
        if unknown:
            raise ValueError(f"Unsupported OAuth credential keys: {sorted(unknown)}")
        for key, val in v.items():
            if isinstance(val, str):
                if not val.strip() or len(val) > 8192:
                    raise ValueError(f"Invalid credential value for '{key}'")
            elif isinstance(val, dict):
                if not val:
                    raise ValueError(f"Invalid empty credential object for '{key}'")
            else:
                raise ValueError(f"Credential value for '{key}' must be a string or object")
        return v


class OAuthTokensStatusResponse(BaseModel):
    user_id: str
    linked_providers: List[str]
    encrypted_at_rest: bool


@router.put("/auth/me/oauth-tokens", response_model=OAuthTokensStatusResponse, tags=["Auth"])
def link_oauth_tokens(
    req: OAuthTokensUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Authenticated endpoint for linking per-user OAuth credentials (encrypted at rest when configured)."""
    is_prod = settings.ENVIRONMENT.strip().lower() == "production"
    has_enc_key = bool(settings.OAUTH_ENCRYPTION_KEY and settings.OAUTH_ENCRYPTION_KEY.strip())
    if is_prod and not has_enc_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OAuth credential storage is unavailable: OAUTH_ENCRYPTION_KEY is not configured.",
        )

    stored_payload = (
        encrypt_oauth_tokens(req.oauth_tokens) if has_enc_key else dict(req.oauth_tokens)
    )
    provider_keys = sorted(req.oauth_tokens.keys())

    db_user = db.query(User).filter(User.id == current_user.id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="Authenticated user not found")

    db_user.oauth_tokens = stored_payload
    audit = AuditLog(
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        action="oauth_tokens_update",
        resource_type="user",
        resource_id=current_user.id,
        details={
            "linked_providers": provider_keys,
            "encrypted_at_rest": has_enc_key,
        },
    )
    db.add(audit)
    db.commit()
    logger.info(
        "Updated OAuth credentials for user %s (keys=%s, encrypted=%s)",
        current_user.id,
        provider_keys,
        has_enc_key,
    )
    return OAuthTokensStatusResponse(
        user_id=current_user.id,
        linked_providers=provider_keys,
        encrypted_at_rest=has_enc_key,
    )


@router.delete("/auth/me/oauth-tokens", response_model=OAuthTokensStatusResponse, tags=["Auth"])
def revoke_oauth_tokens(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Authenticated endpoint for clearing stored per-user OAuth credentials."""
    db_user = db.query(User).filter(User.id == current_user.id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="Authenticated user not found")

    db_user.oauth_tokens = None
    audit = AuditLog(
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        action="oauth_tokens_revoke",
        resource_type="user",
        resource_id=current_user.id,
        details={"linked_providers": []},
    )
    db.add(audit)
    db.commit()
    logger.info("Revoked OAuth credentials for user %s", current_user.id)
    return OAuthTokensStatusResponse(
        user_id=current_user.id,
        linked_providers=[],
        encrypted_at_rest=False,
    )
