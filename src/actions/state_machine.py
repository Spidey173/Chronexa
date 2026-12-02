"""Centralized state machine for ActionProposal status transitions."""

from typing import Dict, Set
from sqlalchemy.orm import Session
from src.db.models import ActionProposal, utcnow


ALLOWED_TRANSITIONS: Dict[str, Set[str]] = {
    "proposed": {"approved", "rejected"},
    "approved": {"executed", "failed"},
    "rejected": set(),
    "executed": set(),
    "failed": set(),
}


class InvalidStateTransitionError(ValueError):
    def __init__(self, current_status: str, target_status: str, detail: str = ""):
        self.current_status = current_status
        self.target_status = target_status
        msg = detail or f"Invalid state transition from '{current_status}' to '{target_status}'"
        super().__init__(msg)


def validate_transition(current_status: str, target_status: str) -> None:
    """Validate that transitioning from current_status to target_status is permitted."""
    allowed = ALLOWED_TRANSITIONS.get(current_status, set())
    if target_status not in allowed:
        raise InvalidStateTransitionError(current_status, target_status)


def atomic_transition(
    db: Session,
    proposal_id: str,
    expected_current: str,
    target_status: str,
) -> bool:
    """Atomically transition a proposal's status using a conditional UPDATE.

    Checks rowcount == 1 so concurrent callers cannot both win the same transition.
    """
    validate_transition(expected_current, target_status)
    rows_updated = (
        db.query(ActionProposal)
        .filter(
            ActionProposal.id == proposal_id,
            ActionProposal.status == expected_current,
        )
        .update(
            {"status": target_status, "updated_at": utcnow()},
            synchronize_session=False,
        )
    )
    return rows_updated == 1
