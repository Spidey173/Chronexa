"""Durable transactional-outbox worker for Chronexa action execution.

Executions are enqueued atomically in the ``action_executions`` table inside the same
database transaction as proposal approval. Workers claim due ``pending`` jobs with an
atomic conditional UPDATE, execute actions via ``ActionExecutor``, retry transient
failures with bounded exponential backoff, and reclaim stale ``running`` leases after
worker crashes or restarts.

Can run either:
- In-process via ``ActionWorkerLoop`` (managed by FastAPI lifespan), or
- As a standalone worker process: ``python -m src.actions.worker``
"""

import logging
import os
import signal
import socket
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from src.actions.adapters import IntegrationTimeoutError
from src.actions.executor import ActionExecutor
from src.actions.state_machine import validate_transition
from src.core.config import settings
from src.core.crypto import decrypt_oauth_tokens
from src.db.models import ActionExecution, ActionProposal, AuditLog, User, utcnow
from src.db.session import SessionLocal

logger = logging.getLogger(__name__)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def default_worker_id() -> str:
    host = socket.gethostname()[:24]
    return f"{host}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def compute_backoff_seconds(
    attempt: int,
    base_sec: Optional[float] = None,
    max_sec: Optional[float] = None,
) -> float:
    """Compute bounded exponential backoff delay in seconds for a failed attempt (1-indexed)."""
    base = (
        float(base_sec)
        if base_sec is not None
        else float(settings.ACTION_EXECUTION_BASE_BACKOFF_SEC)
    )
    cap = (
        float(max_sec) if max_sec is not None else float(settings.ACTION_EXECUTION_MAX_BACKOFF_SEC)
    )
    if base <= 0:
        return 0.0
    exponent = max(0, int(attempt) - 1)
    delay: float = base * (2.0**exponent)
    return min(cap, delay)


def enqueue_action_execution(
    db: Session,
    proposal_id: str,
    approver_id: Optional[str] = None,
    max_attempts: Optional[int] = None,
) -> ActionExecution:
    """Create a durable ``pending`` outbox job in the caller's open DB transaction.

    Caller is responsible for committing the transaction (atomically with proposal approval).
    """
    idempotency_key = f"exec:{proposal_id}"
    existing = (
        db.query(ActionExecution).filter(ActionExecution.idempotency_key == idempotency_key).first()
    )
    if existing is not None:
        return existing

    now = utcnow()
    job = ActionExecution(
        id=str(uuid.uuid4()),
        proposal_id=proposal_id,
        idempotency_key=idempotency_key,
        approver_id=approver_id,
        status="pending",
        attempts=0,
        max_attempts=max_attempts
        if max_attempts is not None
        else max(1, int(settings.ACTION_EXECUTION_MAX_ATTEMPTS)),
        next_attempt_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    return job


def reclaim_stale_executions(
    db: Session,
    lock_timeout_sec: Optional[float] = None,
    now: Optional[datetime] = None,
) -> int:
    """Reclaim ``running`` execution jobs whose worker lease has expired.

    Jobs with remaining attempts are returned to ``pending`` for immediate retry;
    jobs that have exhausted ``max_attempts`` are transitioned to ``failed`` along
    with their parent ``ActionProposal`` and an ``AuditLog`` entry.
    """
    timeout = (
        float(lock_timeout_sec)
        if lock_timeout_sec is not None
        else float(settings.ACTION_EXECUTION_LOCK_TIMEOUT_SEC)
    )
    current = _as_utc(now) if now is not None else utcnow()
    cutoff = current - timedelta(seconds=timeout)

    stale_jobs = (
        db.query(ActionExecution)
        .filter(
            ActionExecution.status == "running",
            ActionExecution.locked_at.is_not(None),
            ActionExecution.locked_at <= cutoff,
        )
        .all()
    )
    if not stale_jobs:
        return 0

    reclaimed = 0
    for job in stale_jobs:
        # Double-check lease expiry in Python for SQLite naive-datetime safety
        if job.locked_at is not None and _as_utc(job.locked_at) > cutoff:
            continue

        if job.attempts < job.max_attempts:
            updated = (
                db.query(ActionExecution)
                .filter(
                    ActionExecution.id == job.id,
                    ActionExecution.status == "running",
                    ActionExecution.locked_at == job.locked_at,
                )
                .update(
                    {
                        "status": "pending",
                        "locked_at": None,
                        "worker_id": None,
                        "next_attempt_at": current,
                        "last_error": "Reclaimed after worker lease timeout",
                        "updated_at": current,
                    },
                    synchronize_session=False,
                )
            )
            if updated == 1:
                reclaimed += 1
        else:
            err_msg = "Execution failed after worker lease timeout and max attempts exhausted"
            updated = (
                db.query(ActionExecution)
                .filter(
                    ActionExecution.id == job.id,
                    ActionExecution.status == "running",
                    ActionExecution.locked_at == job.locked_at,
                )
                .update(
                    {
                        "status": "failed",
                        "locked_at": None,
                        "worker_id": None,
                        "completed_at": current,
                        "updated_at": current,
                        "last_error": err_msg,
                        "result": {"error": err_msg, "attempts": job.attempts},
                    },
                    synchronize_session=False,
                )
            )
            if updated == 1:
                proposal = (
                    db.query(ActionProposal).filter(ActionProposal.id == job.proposal_id).first()
                )
                if proposal is not None and proposal.status == "approved":
                    proposal.status = "failed"
                    proposal.execution_result = {"error": err_msg}
                    proposal.updated_at = current
                    db.add(
                        AuditLog(
                            tenant_id=proposal.tenant_id,
                            user_id=job.approver_id or proposal.user_id,
                            action="execute",
                            resource_type="action_proposal",
                            resource_id=proposal.id,
                            details={
                                "status": "failed",
                                "idempotency_key": job.idempotency_key,
                                "attempts": job.attempts,
                                "result": proposal.execution_result,
                            },
                        )
                    )
                reclaimed += 1

    if reclaimed > 0:
        db.commit()
        logger.warning("Reclaimed %d stale action execution job(s)", reclaimed)
    return reclaimed


def claim_execution_job(
    db: Session,
    worker_id: str,
    proposal_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[ActionExecution]:
    """Atomically claim one due ``pending`` execution job for ``worker_id``.

    Uses a conditional UPDATE on ``status == 'pending'`` so concurrent workers
    cannot claim the same job twice.
    """
    current = _as_utc(now) if now is not None else utcnow()

    query = db.query(ActionExecution).filter(
        ActionExecution.status == "pending",
        or_(
            ActionExecution.next_attempt_at.is_(None),
            ActionExecution.next_attempt_at <= current,
        ),
    )
    if proposal_id is not None:
        query = query.filter(ActionExecution.proposal_id == proposal_id)

    candidates = query.order_by(ActionExecution.created_at.asc()).limit(5).all()
    for candidate in candidates:
        if candidate.next_attempt_at is not None and _as_utc(candidate.next_attempt_at) > current:
            continue

        rows_updated = (
            db.query(ActionExecution)
            .filter(
                ActionExecution.id == candidate.id,
                ActionExecution.status == "pending",
            )
            .update(
                {
                    "status": "running",
                    "attempts": ActionExecution.attempts + 1,
                    "locked_at": current,
                    "worker_id": worker_id,
                    "updated_at": current,
                },
                synchronize_session=False,
            )
        )
        if rows_updated == 1:
            db.commit()
            claimed = db.query(ActionExecution).filter(ActionExecution.id == candidate.id).first()
            return claimed
        db.rollback()

    return None


def process_execution_job(
    job_id: str,
    worker_id: str,
    executor: Optional[ActionExecutor] = None,
    session_factory: Callable[[], Session] = SessionLocal,
) -> str:
    """Execute a previously claimed ``running`` job and persist its outcome or retry schedule.

    Returns one of: ``"executed"``, ``"retry_scheduled"``, ``"failed"``, or ``"skipped"``.
    """
    db = session_factory()
    try:
        job = db.query(ActionExecution).filter(ActionExecution.id == job_id).first()
        if job is None or job.status != "running" or job.worker_id != worker_id:
            return "skipped"

        proposal = db.query(ActionProposal).filter(ActionProposal.id == job.proposal_id).first()
        now = utcnow()

        # Defense-in-depth guard: NEVER execute missing, rejected, or already-terminal proposals
        if proposal is None or proposal.status != "approved":
            reason = (
                "Proposal not found"
                if proposal is None
                else f"Proposal in non-executable state '{proposal.status}'"
            )
            job.status = "failed"
            job.locked_at = None
            job.worker_id = None
            job.completed_at = now
            job.updated_at = now
            job.last_error = reason
            job.result = {"error": reason, "skipped": True}
            db.commit()
            logger.warning("Skipped execution job %s: %s", job.id, reason)
            return "skipped"

        # Fetch and decrypt user credentials if available
        user_creds = None
        user_id_for_audit = job.approver_id or proposal.user_id
        if proposal.user_id:
            user = db.query(User).filter(User.id == proposal.user_id).first()
            if user and user.oauth_tokens:
                user_creds = decrypt_oauth_tokens(user.oauth_tokens)

        active_executor = executor or ActionExecutor()
        try:
            results = active_executor.execute(proposal.payload, user_credentials=user_creds)
            done_at = utcnow()
            validate_transition(proposal.status, "executed")
            proposal.status = "executed"
            proposal.execution_result = results
            proposal.updated_at = done_at

            job.status = "executed"
            job.result = results
            job.locked_at = None
            job.worker_id = None
            job.last_error = None
            job.completed_at = done_at
            job.updated_at = done_at

            db.add(
                AuditLog(
                    tenant_id=proposal.tenant_id,
                    user_id=user_id_for_audit,
                    action="execute",
                    resource_type="action_proposal",
                    resource_id=proposal.id,
                    details={
                        "status": "executed",
                        "idempotency_key": job.idempotency_key,
                        "attempts": job.attempts,
                        "result": results,
                    },
                )
            )
            db.commit()
            return "executed"
        except Exception as exc:
            err_time = utcnow()
            err_msg = str(exc)
            is_ambiguous_timeout = isinstance(exc, IntegrationTimeoutError)
            logger.exception(
                "Action execution attempt %d/%d failed for proposal %s",
                job.attempts,
                job.max_attempts,
                proposal.id,
            )

            # Never blindly auto-retry ambiguous post-dispatch timeouts (risk of duplicate sends)
            if not is_ambiguous_timeout and job.attempts < job.max_attempts:
                delay = compute_backoff_seconds(job.attempts)
                job.status = "pending"
                job.locked_at = None
                job.worker_id = None
                job.next_attempt_at = err_time + timedelta(seconds=delay)
                job.last_error = err_msg
                job.result = {"error": err_msg, "attempt": job.attempts}
                job.updated_at = err_time
                db.commit()
                return "retry_scheduled"

            # Retries exhausted or ambiguous timeout -> mark both job and proposal failed
            failure_payload = {
                "error": err_msg,
                "attempts": job.attempts,
                "ambiguous_timeout": is_ambiguous_timeout,
                "requires_reconciliation": is_ambiguous_timeout,
            }
            if proposal.status == "approved":
                proposal.status = "failed"
            proposal.execution_result = failure_payload
            proposal.updated_at = err_time

            job.status = "failed"
            job.locked_at = None
            job.worker_id = None
            job.last_error = err_msg
            job.result = failure_payload
            job.completed_at = err_time
            job.updated_at = err_time

            db.add(
                AuditLog(
                    tenant_id=proposal.tenant_id,
                    user_id=user_id_for_audit,
                    action="execute",
                    resource_type="action_proposal",
                    resource_id=proposal.id,
                    details={
                        "status": "failed",
                        "idempotency_key": job.idempotency_key,
                        "attempts": job.attempts,
                        "result": proposal.execution_result,
                    },
                )
            )
            db.commit()
            return "failed"
    except Exception:
        db.rollback()
        logger.exception("Unexpected worker error processing execution job %s", job_id)
        return "failed"
    finally:
        db.close()


def run_worker_once(
    worker_id: Optional[str] = None,
    executor: Optional[ActionExecutor] = None,
    max_jobs: int = 10,
    session_factory: Callable[[], Session] = SessionLocal,
    now: Optional[datetime] = None,
) -> int:
    """Reclaim stale locks and process up to ``max_jobs`` due execution jobs."""
    active_worker_id = worker_id or default_worker_id()

    db = session_factory()
    try:
        reclaim_stale_executions(db, now=now)
    except OperationalError:
        db.rollback()
        return 0
    finally:
        db.close()

    processed = 0
    for _ in range(max_jobs):
        db = session_factory()
        try:
            job = claim_execution_job(db, worker_id=active_worker_id, now=now)
            job_id = job.id if job is not None else None
        except OperationalError:
            db.rollback()
            break
        finally:
            db.close()

        if job_id is None:
            break

        process_execution_job(
            job_id=job_id,
            worker_id=active_worker_id,
            executor=executor,
            session_factory=session_factory,
        )
        processed += 1

    return processed


def execute_proposal_now(
    proposal_id: str,
    approver_id: Optional[str] = None,
    executor: Optional[ActionExecutor] = None,
    session_factory: Callable[[], Session] = SessionLocal,
) -> str:
    """Fast-path idempotent execution for a specific approved proposal.

    If an outbox row does not yet exist (e.g., direct invocation from legacy callers),
    creates one only when the proposal is currently in ``approved`` state.
    """
    active_worker_id = default_worker_id()
    db = session_factory()
    job_id: Optional[str] = None
    try:
        proposal = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        if proposal is None or proposal.status != "approved":
            return "skipped"

        idempotency_key = f"exec:{proposal_id}"
        existing = (
            db.query(ActionExecution)
            .filter(ActionExecution.idempotency_key == idempotency_key)
            .first()
        )
        if existing is None:
            enqueue_action_execution(db, proposal_id=proposal_id, approver_id=approver_id)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()

        claimed = claim_execution_job(db, worker_id=active_worker_id, proposal_id=proposal_id)
        job_id = claimed.id if claimed is not None else None
    finally:
        db.close()

    if job_id is None:
        return "skipped"

    return process_execution_job(
        job_id=job_id,
        worker_id=active_worker_id,
        executor=executor,
        session_factory=session_factory,
    )


class ActionWorkerLoop:
    """Background daemon polling loop for draining durable action executions."""

    def __init__(
        self,
        poll_interval_sec: Optional[float] = None,
        worker_id: Optional[str] = None,
        session_factory: Callable[[], Session] = SessionLocal,
    ):
        self.poll_interval_sec = max(
            0.2,
            float(
                poll_interval_sec
                if poll_interval_sec is not None
                else settings.ACTION_WORKER_POLL_INTERVAL_SEC
            ),
        )
        self.worker_id = worker_id or default_worker_id()
        self.session_factory = session_factory
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"chronexa-action-worker-{self.worker_id}",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "Started ActionWorkerLoop (%s, poll=%.1fs)",
            self.worker_id,
            self.poll_interval_sec,
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                run_worker_once(
                    worker_id=self.worker_id,
                    session_factory=self.session_factory,
                )
            except Exception:
                logger.exception("Unhandled error in ActionWorkerLoop iteration")
            self._stop_event.wait(self.poll_interval_sec)


def main() -> None:
    """Standalone CLI entrypoint: ``python -m src.actions.worker``."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %d; shutting down action worker...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    worker_id = default_worker_id()
    poll_interval = max(0.2, float(settings.ACTION_WORKER_POLL_INTERVAL_SEC))
    logger.info("Chronexa standalone action worker started (worker_id=%s)", worker_id)

    while not stop_event.is_set():
        try:
            processed = run_worker_once(worker_id=worker_id)
            if processed > 0:
                continue
        except Exception:
            logger.exception("Error in standalone action worker loop")
        stop_event.wait(poll_interval)

    logger.info("Chronexa standalone action worker stopped cleanly.")


if __name__ == "__main__":
    main()
