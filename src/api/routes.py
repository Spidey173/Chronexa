"""FastAPI route definitions for Chronexa: /query, /actions/propose, approve, reject, /health."""

import logging
import os
import re
import uuid
from datetime import timedelta, timezone
from typing import Optional, Dict, Any, List
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query, Response, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.core.config import settings
from src.core.crypto import encrypt_oauth_tokens, decrypt_oauth_tokens
from src.db.session import get_db, SessionLocal
from src.db.models import User, ActionProposal, AuditLog, ActionExecution, RefreshToken, utcnow
from src.api.schemas import (
    QueryRequest,
    QueryResponse,
    ActionProposeRequest,
    ActionProposalResponse,
    ActionApproveResponse,
    ActionRejectResponse,
    HealthResponse,
)
from src.api.deps import (
    get_engine,
    EngineState,
    get_current_user,
    get_optional_current_user,
    require_role,
)
from src.actions.schema import ActionValidationError
from src.actions.executor import ActionExecutor
from src.actions.state_machine import (
    atomic_transition,
    validate_transition,
    InvalidStateTransitionError,
)
from src.pipeline import search_single
from src.retrieval.temporal import parse_iso_datetime
from src.core.auth import (
    create_access_token,
    generate_refresh_token,
    get_password_hash,
    hash_refresh_token,
    has_sufficient_role,
    needs_password_rehash,
    verify_password,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _require_demo_or_401(current_user: Optional[User], route_label: str) -> Optional[User]:
    """Allow unauthenticated access ONLY when DEMO_MODE=true, logging a warning."""
    if current_user is not None:
        return current_user
    if getattr(settings, "DEMO_MODE", False):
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


# ---------------------------------------------------------------------------
# Background Execution Worker
# ---------------------------------------------------------------------------
# NOTE: FastAPI BackgroundTasks runs in-process and is NOT durable across
# server restarts, crashes, or serverless function timeouts.
# Production replacement: enqueue execution jobs to a durable task queue
# (e.g., Celery + Redis, Temporal, or AWS SQS + worker) keyed by idempotency_key.
def execute_proposal_background(proposal_id: str, approver_id: Optional[str] = None):
    """Idempotent background execution of approved action proposals."""
    db: Session = SessionLocal()
    idempotency_key = f"exec:{proposal_id}"
    try:
        proposal = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        if not proposal or proposal.status != "approved":
            return

        # Claim execution slot via unique idempotency_key so retries never double-execute
        exec_record = ActionExecution(
            proposal_id=proposal_id,
            idempotency_key=idempotency_key,
            status="running",
        )
        db.add(exec_record)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            return

        # Fetch and decrypt user credentials if available
        user_creds = None
        user_id_for_audit = approver_id or proposal.user_id
        if proposal.user_id:
            user = db.query(User).filter(User.id == proposal.user_id).first()
            if user and user.oauth_tokens:
                user_creds = decrypt_oauth_tokens(user.oauth_tokens)

        executor = ActionExecutor()
        try:
            results = executor.execute(proposal.payload, user_credentials=user_creds)
            validate_transition(proposal.status, "executed")
            proposal.status = "executed"
            proposal.execution_result = results
            exec_record.status = "executed"
            exec_record.result = results
        except Exception as e:
            logger.exception("Action execution failed for proposal %s", proposal_id)
            if proposal.status == "approved":
                proposal.status = "failed"
            proposal.execution_result = {"error": str(e)}
            exec_record.status = "failed"
            exec_record.result = {"error": str(e)}

        # Write execution to audit log with user id
        audit = AuditLog(
            user_id=user_id_for_audit,
            action="execute",
            resource_type="action_proposal",
            resource_id=proposal.id,
            details={
                "status": proposal.status,
                "idempotency_key": idempotency_key,
                "result": proposal.execution_result,
            },
        )
        db.add(audit)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Unexpected error executing proposal %s", proposal_id)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Health Endpoint
# ---------------------------------------------------------------------------
@router.get("/health", response_model=HealthResponse, tags=["System"])
@router.get("/api/health", response_model=HealthResponse, include_in_schema=False)
def health_check(
    response: Response,
    engine: EngineState = Depends(get_engine),
    db: Session = Depends(get_db),
):
    db_status = "connected"
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        logger.warning("Database health check failed.", exc_info=True)
        db_status = "disconnected"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    vec_count = 0
    if hasattr(engine.retriever, "dense") and engine.retriever.dense is not None:
        if (
            hasattr(engine.retriever.dense, "vector_store")
            and engine.retriever.dense.vector_store is not None
        ):
            vec_count = engine.retriever.dense.vector_store.count()
        elif hasattr(engine.retriever.dense, "embedding_cache"):
            vec_count = len(engine.retriever.dense.embedding_cache)

    is_cloud = bool(
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("RENDER")
        or os.environ.get("FLY_ALLOC_ID")
        or os.environ.get("K_SERVICE")
    )
    # loopback_only was originally for local-only binding (127.0.0.1); on cloud/serverless it is False
    is_loopback = False if is_cloud else bool(getattr(settings, "LOOPBACK_ONLY", True))
    mode_str = "cloud_serverless" if is_cloud else "live_local_engine"
    is_offline = settings.CHRONEXA_OFFLINE

    rate_limiter_mode = (
        "hybrid_postgres_memory"
        if (getattr(settings, "DATABASE_URL", None) and "postgresql" in settings.DATABASE_URL)
        else "in_memory_per_instance"
    )

    return HealthResponse(
        status="ok" if db_status == "connected" else "degraded",
        mode=mode_str,
        database=db_status,
        vector_store_count=vec_count,
        corpus_size=engine.corpus_size,
        offline=is_offline,
        loopback_only=is_loopback,
        version="2.0.0",
        rate_limiter=rate_limiter_mode,
    )


# ---------------------------------------------------------------------------
# Query Endpoints (/query & /api/search)
# ---------------------------------------------------------------------------
@router.post("/query", response_model=QueryResponse, tags=["Retrieval"])
@router.post("/api/search", response_model=QueryResponse, include_in_schema=False)
def search_query(
    req: QueryRequest,
    engine: EngineState = Depends(get_engine),
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    _require_demo_or_401(current_user, "/query")
    if not req.query or not req.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty and must be a string")

    if len(req.query) > 2000:
        raise HTTPException(
            status_code=400, detail="Query exceeds maximum allowed length of 2000 characters"
        )

    try:
        parse_iso_datetime(req.as_of)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid as_of timestamp: {str(e)}")

    if req.mode not in ("hybrid", "bm25"):
        raise HTTPException(
            status_code=400, detail=f"Invalid mode '{req.mode}': must be one of ['bm25', 'hybrid']"
        )

    if not (1 <= req.top_k <= 50):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid top_k '{req.top_k}': must be an integer between 1 and 50",
        )

    res = search_single(
        query=req.query,
        as_of=req.as_of,
        mode=req.mode,
        top_k=req.top_k,
        generate_answer=True,
        retriever=engine.retriever,
        generator=engine.generator,
        rerank=req.rerank,
    )

    formatted_results = []
    for r in res["results"]:
        formatted_results.append(
            {
                "unit_id": r["id"],
                "id": r["id"],
                "channel": r.get("record", ""),
                "record": r.get("record", ""),
                "sender": r.get("speaker", ""),
                "speaker": r.get("speaker", ""),
                "time": r["time"],
                "text": r["text"],
                "score": round(float(r["score"]), 4),
            }
        )

    return QueryResponse(
        query=res["query"],
        as_of=res["as_of"],
        mode=req.mode,
        answer=res["answer"],
        results=formatted_results,
        sources=res.get("sources", []),
        count=len(formatted_results),
        status="success",
    )


@router.get("/query", response_model=QueryResponse, tags=["Retrieval"])
@router.get("/api/search", response_model=QueryResponse, include_in_schema=False)
def search_query_get(
    q: str = Query(..., min_length=1, max_length=2000),
    as_of: str = Query("2026-09-18T18:00:00-07:00"),
    mode: str = Query("hybrid"),
    top_k: int = Query(10, ge=1, le=50),
    rerank: bool = Query(False, description="Enable heavy cross-encoder reranking"),
    engine: EngineState = Depends(get_engine),
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    req = QueryRequest(query=q, as_of=as_of, mode=mode, top_k=top_k, rerank=rerank)
    return search_query(req, engine, current_user)


# ---------------------------------------------------------------------------
# Action Proposal Logic
# ---------------------------------------------------------------------------
def _proposal_to_response(
    proposal: ActionProposal, include_execution_result: bool = False
) -> ActionProposalResponse:
    """Serialize an ActionProposal ORM row into its API response model."""
    return ActionProposalResponse(
        id=proposal.id,
        user_id=proposal.user_id,
        command=proposal.command,
        as_of=proposal.as_of,
        status=proposal.status,
        predicted=proposal.payload,
        created_at=proposal.created_at,
        updated_at=proposal.updated_at,
        execution_result=proposal.execution_result if include_execution_result else None,
    )


def _propose_action_impl(
    req: ActionProposeRequest, db: Session, engine: EngineState, current_user: User
) -> ActionProposalResponse:
    if not req.command or not req.command.strip():
        raise HTTPException(
            status_code=400,
            detail="Missing or invalid 'command' parameter (must be non-empty string)",
        )

    try:
        parse_iso_datetime(req.as_of)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid as_of timestamp: {str(e)}")

    try:
        actions = engine.action_parser.parse(command=req.command, as_of=req.as_of)
    except ActionValidationError as e:
        raise HTTPException(status_code=400, detail=f"Action validation error: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error parsing action command: {str(e)}")

    # Cap demo sandbox database writes (max 100 proposals, max 200 audit logs) to prevent storage bloat.
    # Production enterprise deployments with persistent PostgreSQL retain a complete, append-only immutable audit trail.
    is_demo_sandbox = bool(
        settings.DEMO_MODE or os.environ.get("VERCEL") or settings.CHRONEXA_OFFLINE
    )
    if is_demo_sandbox:
        try:
            prop_count = db.query(ActionProposal).count()
            if prop_count >= 100:
                oldest_props = (
                    db.query(ActionProposal)
                    .order_by(ActionProposal.created_at.asc())
                    .limit(prop_count - 99)
                    .all()
                )
                old_ids = [p.id for p in oldest_props]
                db.query(AuditLog).filter(AuditLog.resource_id.in_(old_ids)).delete(
                    synchronize_session=False
                )
                db.query(ActionProposal).filter(ActionProposal.id.in_(old_ids)).delete(
                    synchronize_session=False
                )

            audit_count = db.query(AuditLog).count()
            if audit_count >= 200:
                oldest_audits = (
                    db.query(AuditLog)
                    .order_by(AuditLog.timestamp.asc())
                    .limit(audit_count - 199)
                    .all()
                )
                old_audit_ids = [a.id for a in oldest_audits]
                db.query(AuditLog).filter(AuditLog.id.in_(old_audit_ids)).delete(
                    synchronize_session=False
                )
        except Exception:
            logger.warning(
                "Demo sandbox auto-pruning failed; continuing without pruning.",
                exc_info=True,
            )

    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        user_id=current_user.id,
        command=req.command,
        as_of=req.as_of,
        status="proposed",
        payload=actions,
    )
    db.add(proposal)

    # Write audit log with user id
    audit = AuditLog(
        user_id=current_user.id,
        action="propose",
        resource_type="action_proposal",
        resource_id=proposal.id,
        details={"command": req.command, "actions_count": len(actions)},
    )
    db.add(audit)
    db.commit()
    db.refresh(proposal)

    return _proposal_to_response(proposal)


@router.post("/actions/propose", response_model=ActionProposalResponse, tags=["Actions"])
def propose_action(
    req: ActionProposeRequest,
    db: Session = Depends(get_db),
    engine: EngineState = Depends(get_engine),
    current_user: User = Depends(get_current_user),
):
    """Enforces JWT Bearer token authentication with user identity on every request."""
    return _propose_action_impl(req, db, engine, current_user)


@router.post("/api/action", include_in_schema=False)
def api_action_compat(
    req: ActionProposeRequest,
    db: Session = Depends(get_db),
    engine: EngineState = Depends(get_engine),
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    """Legacy compatibility route for frontend; requires auth unless DEMO_MODE=true."""
    user = _require_demo_or_401(current_user, "/api/action")
    if user is None:
        user = get_demo_user(db)
    return _propose_action_impl(req, db, engine, user)


# ---------------------------------------------------------------------------
# Approve & Reject Endpoints (RBAC Enforced)
# ---------------------------------------------------------------------------
@router.post(
    "/actions/{proposal_id}/approve", response_model=ActionApproveResponse, tags=["Actions"]
)
def approve_action(
    proposal_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("operator")),
):
    """Only operator+ can approve actions; atomic transition prevents double-execution."""
    # Atomic conditional UPDATE: only one concurrent caller can transition proposed -> approved
    won = atomic_transition(db, proposal_id, "proposed", "approved")
    if not won:
        db.rollback()
        proposal = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        if not proposal:
            raise HTTPException(
                status_code=404, detail=f"Action proposal '{proposal_id}' not found"
            )
        if proposal.status in ("approved", "executed"):
            raise HTTPException(
                status_code=409,
                detail=f"Invalid state: proposal '{proposal_id}' has already been {proposal.status}",
            )
        if proposal.status == "rejected":
            raise HTTPException(
                status_code=400,
                detail=f"Invalid state: rejected proposal '{proposal_id}' cannot be approved or executed",
            )
        raise HTTPException(
            status_code=400, detail=f"Invalid proposal state '{proposal.status}' for approval"
        )

    proposal = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()

    # Write approval to audit log with operator user id
    audit = AuditLog(
        user_id=current_user.id,
        action="approve",
        resource_type="action_proposal",
        resource_id=proposal_id,
        details={"command": proposal.command if proposal else ""},
    )
    db.add(audit)
    db.commit()

    # Schedule decoupled background execution
    background_tasks.add_task(execute_proposal_background, proposal_id, current_user.id)

    return ActionApproveResponse(
        id=proposal_id,
        status="approved",
        message="Action proposal approved successfully. Execution enqueued in background.",
    )


@router.post("/actions/{proposal_id}/reject", response_model=ActionRejectResponse, tags=["Actions"])
def reject_action(
    proposal_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """Rejects proposal (owner, operator, or admin only) and writes to audit_log with user id."""
    proposal = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
    if not proposal:
        raise HTTPException(status_code=404, detail=f"Action proposal '{proposal_id}' not found")

    is_owner = proposal.user_id == current_user.id
    is_privileged = has_sufficient_role(current_user.role, "operator")
    if not (is_owner or is_privileged):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only the proposal owner, an operator, or an admin can reject this proposal.",
        )

    try:
        validate_transition(proposal.status, "rejected")
    except InvalidStateTransitionError:
        if proposal.status == "executed":
            raise HTTPException(
                status_code=400, detail="Cannot reject an already executed proposal"
            )
        if proposal.status == "rejected":
            raise HTTPException(status_code=400, detail="Proposal is already rejected")
        raise HTTPException(
            status_code=400, detail=f"Cannot reject proposal in state '{proposal.status}'"
        )

    won = atomic_transition(db, proposal_id, "proposed", "rejected")
    if not won:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Proposal state changed concurrently; cannot reject"
        )

    # Write rejection to audit log with user id
    audit = AuditLog(
        user_id=current_user.id,
        action="reject",
        resource_type="action_proposal",
        resource_id=proposal.id,
        details={"command": proposal.command},
    )
    db.add(audit)
    db.commit()

    return ActionRejectResponse(
        id=proposal.id, status="rejected", message="Action proposal rejected successfully."
    )


@router.get("/actions/{proposal_id}", response_model=ActionProposalResponse, tags=["Actions"])
def get_action_proposal(
    proposal_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    proposal = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
    if not proposal:
        raise HTTPException(status_code=404, detail=f"Action proposal '{proposal_id}' not found")

    is_owner = proposal.user_id == current_user.id
    is_privileged = has_sufficient_role(current_user.role, "operator")
    if not (is_owner or is_privileged):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: You do not have permission to view this action proposal.",
        )

    return _proposal_to_response(proposal, include_execution_result=True)


# ---------------------------------------------------------------------------
# Auth / Token Endpoints
# ---------------------------------------------------------------------------
_EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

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
    access_token = create_access_token({"sub": user.id, "email": user.email, "role": user.role})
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
    db.add(user)
    db.flush()

    token_resp, _ = _issue_token_pair(db, user)
    db.commit()
    return token_resp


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

    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found")

    old_role = target_user.role
    target_user.role = req.role
    audit = AuditLog(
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
    """Rotate a valid refresh token and revoke the entire token family if reuse is detected."""
    token_hash = hash_refresh_token(req.refresh_token)
    stored = db.query(RefreshToken).filter(RefreshToken.token_hash == token_hash).first()
    if not stored:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    now = utcnow()
    if stored.revoked_at is not None:
        # Refresh token reuse detected: revoke the entire token family immediately
        db.query(RefreshToken).filter(
            RefreshToken.family_id == stored.family_id,
            RefreshToken.revoked_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)
        db.add(
            AuditLog(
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

    if _as_utc(stored.expires_at) <= now:
        stored.revoked_at = now
        db.commit()
        raise HTTPException(status_code=401, detail="Refresh token has expired")

    user = db.query(User).filter(User.id == stored.user_id).first()
    if not user:
        stored.revoked_at = now
        db.commit()
        raise HTTPException(status_code=401, detail="User associated with refresh token not found")

    token_resp, new_row = _issue_token_pair(db, user, family_id=stored.family_id)
    stored.revoked_at = now
    stored.replaced_by_id = new_row.id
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
                user_id=current_user.id,
                action="logout",
                resource_type="user",
                resource_id=current_user.id,
                details={"revoked_tokens": revoked_count, "revoke_all": req.revoke_all},
            )
        )
    db.commit()
    return LogoutResponse(status="logged_out", revoked_tokens=revoked_count)
