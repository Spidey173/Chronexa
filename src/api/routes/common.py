"""Shared helpers for Chronexa API route modules."""

import logging
import uuid
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from src.core.config import settings
from src.db.models import User

logger = logging.getLogger(__name__)


def require_demo_or_401(current_user: Optional[User], route_label: str) -> Optional[User]:
    """Allow unauthenticated access ONLY when DEMO_MODE=true in non-production, logging a warning."""
    if current_user is not None:
        return current_user
    is_prod = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower() == "production"
    if getattr(settings, "DEMO_MODE", False) and not is_prod:
        logger.warning("DEMO_MODE=true: allowing unauthenticated access to %s", route_label)
        return None
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing Bearer authentication token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_demo_user(db: Session) -> User:
    """Return a low-privilege demo viewer account when DEMO_MODE=true."""
    u = db.query(User).filter(User.email == "demo@chronexa.local").first()
    if not u:
        u = User(
            id=str(uuid.uuid4()),
            email="demo@chronexa.local",
            role="viewer",
            hashed_password=None,
        )
        db.add(u)
        db.commit()
        db.refresh(u)
    return u
