"""Modularized FastAPI router package for Chronexa."""

from fastapi import APIRouter

from src.api.routes.actions import (
    _propose_action_impl,
    _proposal_to_response,
    execute_proposal_background,
    router as actions_router,
)
from src.api.routes.auth import (
    LoginRequest,
    LogoutRequest,
    LogoutResponse,
    RefreshTokenRequest,
    RegisterRequest,
    RoleUpdateRequest,
    RoleUpdateResponse,
    TokenResponse,
    router as auth_router,
)
from src.api.routes.common import get_demo_user, require_demo_or_401 as _require_demo_or_401
from src.api.routes.health import router as health_router
from src.api.routes.ingest import router as ingest_router
from src.api.routes.oauth import (
    ALLOWED_OAUTH_TOKEN_KEYS,
    OAuthTokensStatusResponse,
    OAuthTokensUpdateRequest,
    router as oauth_router,
)
from src.api.routes.search import router as search_router

router = APIRouter()
router.include_router(health_router)
router.include_router(search_router)
router.include_router(actions_router)
router.include_router(auth_router)
router.include_router(oauth_router)
router.include_router(ingest_router)

__all__ = [
    "ALLOWED_OAUTH_TOKEN_KEYS",
    "LoginRequest",
    "LogoutRequest",
    "LogoutResponse",
    "OAuthTokensStatusResponse",
    "OAuthTokensUpdateRequest",
    "RefreshTokenRequest",
    "RegisterRequest",
    "RoleUpdateRequest",
    "RoleUpdateResponse",
    "TokenResponse",
    "_proposal_to_response",
    "_propose_action_impl",
    "_require_demo_or_401",
    "execute_proposal_background",
    "get_demo_user",
    "router",
]
