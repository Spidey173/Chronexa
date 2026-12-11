"""Action proposal, approval, rejection, and status endpoints."""

import logging
import uuid
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.orm import Session

from src.actions.schema import ActionValidationError
from src.actions.state_machine import (
    InvalidStateTransitionError,
    atomic_transition,
    validate_transition,
)
from src.actions.worker import enqueue_action_execution, execute_proposal_now
from src.api.deps import (
    EngineState,
    get_current_user,
    get_engine,
    get_optional_current_user,
    require_role,
)
from src.api.routes.common import get_demo_user, require_demo_or_401
from src.api.schemas import (
    ActionApproveResponse,
    ActionProposalResponse,
    ActionProposeRequest,
    ActionRejectResponse,
)
from src.core.auth import has_sufficient_role
from src.core.config import settings
from src.db.models import ActionProposal, AuditLog, User
from src.db.session import get_db
from src.retrieval.temporal import parse_iso_datetime

logger = logging.getLogger(__name__)
router = APIRouter()


def execute_proposal_background(proposal_id: str, approver_id: Optional[str] = None) -> str:
    """Idempotent fast-path execution trigger backed by the durable action_executions outbox."""
    return execute_proposal_now(proposal_id=proposal_id, approver_id=approver_id)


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
        raise HTTPException(status_code=400, detail=f"Invalid as_of timestamp: {str(e)}") from e

    try:
        actions = engine.action_parser.parse(
            command=req.command,
            as_of=req.as_of,
            db=db,
            tenant_id=current_user.tenant_id,
        )
    except ActionValidationError as e:
        raise HTTPException(status_code=400, detail=f"Action validation error: {str(e)}") from e
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error parsing action command: {str(e)}"
        ) from e

    # Cap demo sandbox database writes (max 100 proposals, max 200 audit logs) to prevent storage bloat.
    # Only active in explicit non-production DEMO_MODE; offline mode never prunes proposals or audit logs.
    is_demo_sandbox = bool(
        settings.DEMO_MODE and settings.ENVIRONMENT.strip().lower() != "production"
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
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        command=req.command,
        as_of=req.as_of,
        status="proposed",
        payload=actions,
    )
    db.add(proposal)

    audit = AuditLog(
        tenant_id=current_user.tenant_id,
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
    user = require_demo_or_401(current_user, "/api/action")
    if user is None:
        user = get_demo_user(db)
    return _propose_action_impl(req, db, engine, user)


@router.post(
    "/actions/{proposal_id}/approve", response_model=ActionApproveResponse, tags=["Actions"]
)
def approve_action(
    proposal_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("operator")),
):
    """Only operator+ in the same tenant can approve actions; atomic transition prevents double-execution."""
    proposal = (
        db.query(ActionProposal)
        .filter(
            ActionProposal.id == proposal_id, ActionProposal.tenant_id == current_user.tenant_id
        )
        .first()
    )
    if not proposal:
        raise HTTPException(status_code=404, detail=f"Action proposal '{proposal_id}' not found")

    won = atomic_transition(db, proposal_id, "proposed", "approved")
    if not won:
        db.rollback()
        proposal = (
            db.query(ActionProposal)
            .filter(
                ActionProposal.id == proposal_id,
                ActionProposal.tenant_id == current_user.tenant_id,
            )
            .first()
        )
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

    # Enqueue durable outbox execution job atomically in the same transaction as approval
    enqueue_action_execution(db, proposal_id=proposal_id, approver_id=current_user.id)

    audit = AuditLog(
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        action="approve",
        resource_type="action_proposal",
        resource_id=proposal_id,
        details={"command": proposal.command if proposal else ""},
    )
    db.add(audit)
    db.commit()

    if settings.ACTION_WORKER_ENABLED:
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
    """Rejects proposal (owner, operator, or admin in the same tenant) and writes to audit_log."""
    proposal = (
        db.query(ActionProposal)
        .filter(
            ActionProposal.id == proposal_id, ActionProposal.tenant_id == current_user.tenant_id
        )
        .first()
    )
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
    except InvalidStateTransitionError as e:
        if proposal.status == "executed":
            raise HTTPException(
                status_code=400, detail="Cannot reject an already executed proposal"
            ) from e
        if proposal.status == "rejected":
            raise HTTPException(status_code=400, detail="Proposal is already rejected") from e
        raise HTTPException(
            status_code=400, detail=f"Cannot reject proposal in state '{proposal.status}'"
        ) from e

    won = atomic_transition(db, proposal_id, "proposed", "rejected")
    if not won:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Proposal state changed concurrently; cannot reject"
        )

    audit = AuditLog(
        tenant_id=current_user.tenant_id,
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
    proposal = (
        db.query(ActionProposal)
        .filter(
            ActionProposal.id == proposal_id, ActionProposal.tenant_id == current_user.tenant_id
        )
        .first()
    )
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
