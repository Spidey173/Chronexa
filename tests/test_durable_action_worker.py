"""Tests for Phase 5: Durable transactional-outbox action execution worker."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
import subprocess
import sys
import uuid

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker
import pytest

from src.actions.worker import (
    ActionWorkerLoop,
    claim_execution_job,
    compute_backoff_seconds,
    enqueue_action_execution,
    process_execution_job,
    reclaim_stale_executions,
    run_worker_once,
)
from src.core.config import ROOT_DIR
from src.db.models import ActionExecution, ActionProposal, AuditLog, User, utcnow
from src.db.session import Base


def _make_isolated_session_factory(tmp_path):
    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("postgresql"):
        eng = create_engine(db_url, pool_pre_ping=True)
        return sessionmaker(autocommit=False, autoflush=False, bind=eng), eng
    db_path = tmp_path / f"worker_{uuid.uuid4().hex[:8]}.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(autocommit=False, autoflush=False, bind=eng), eng


@pytest.fixture(autouse=True)
def _clean_postgres_worker_state():
    """Ensure tests sharing a PostgreSQL database start and end with a clean outbox table."""
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("postgresql"):
        yield
        return

    eng = create_engine(db_url, pool_pre_ping=True)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _clear():
        db = factory()
        try:
            db.query(ActionExecution).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

    _clear()
    try:
        yield
    finally:
        _clear()
        eng.dispose()


def _seed_approved_proposal(db, status: str = "approved") -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    proposal_id = str(uuid.uuid4())
    user = User(
        id=user_id,
        email=f"op_{uuid.uuid4().hex[:6]}@chronexa.test",
        role="operator",
        hashed_password=None,
    )
    proposal = ActionProposal(
        id=proposal_id,
        user_id=user_id,
        command="Open Figma",
        as_of="2026-09-18T18:00:00-07:00",
        status=status,
        payload=[{"type": "app.open", "args": {"app": "Figma"}}],
    )
    db.add(user)
    db.add(proposal)
    db.commit()
    return user_id, proposal_id


class _FlakyExecutor:
    """Fails ``fail_times`` times before succeeding."""

    def __init__(self, fail_times: int):
        self.fail_times = fail_times
        self.calls = 0

    def execute(self, payload, user_credentials=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError(f"Transient upstream error #{self.calls}")
        return [{"status": "ok", "call": self.calls, "payload": payload}]


def test_compute_backoff_seconds_bounded():
    assert compute_backoff_seconds(1, base_sec=2.0, max_sec=10.0) == 2.0
    assert compute_backoff_seconds(2, base_sec=2.0, max_sec=10.0) == 4.0
    assert compute_backoff_seconds(3, base_sec=2.0, max_sec=10.0) == 8.0
    assert compute_backoff_seconds(4, base_sec=2.0, max_sec=10.0) == 10.0
    assert compute_backoff_seconds(10, base_sec=2.0, max_sec=10.0) == 10.0


def test_outbox_survives_restart_and_executes_once(tmp_path):
    factory, eng = _make_isolated_session_factory(tmp_path)
    try:
        db = factory()
        user_id, proposal_id = _seed_approved_proposal(db)
        job = enqueue_action_execution(db, proposal_id, approver_id=user_id, max_attempts=3)
        db.commit()
        job_id = job.id
        db.close()

        # Simulate restart: a brand-new worker drains the durable outbox
        executor = _FlakyExecutor(fail_times=0)
        processed = run_worker_once(
            worker_id="worker-restart-1", executor=executor, session_factory=factory
        )
        assert processed == 1
        assert executor.calls == 1

        # Second pass does nothing (idempotent)
        processed_again = run_worker_once(
            worker_id="worker-restart-2", executor=executor, session_factory=factory
        )
        assert processed_again == 0
        assert executor.calls == 1

        db = factory()
        refreshed_job = db.query(ActionExecution).filter(ActionExecution.id == job_id).first()
        refreshed_prop = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        audits = (
            db.query(AuditLog)
            .filter(AuditLog.resource_id == proposal_id, AuditLog.action == "execute")
            .all()
        )
        assert refreshed_job is not None
        assert refreshed_job.status == "executed"
        assert refreshed_job.attempts == 1
        assert refreshed_job.completed_at is not None
        assert refreshed_job.locked_at is None
        assert refreshed_prop is not None
        assert refreshed_prop.status == "executed"
        assert refreshed_prop.execution_result is not None
        assert len(audits) == 1
        assert audits[0].user_id == user_id
        db.close()
    finally:
        eng.dispose()


def test_transient_failure_retries_with_backoff_then_succeeds(tmp_path):
    factory, eng = _make_isolated_session_factory(tmp_path)
    try:
        db = factory()
        user_id, proposal_id = _seed_approved_proposal(db)
        job = enqueue_action_execution(db, proposal_id, approver_id=user_id, max_attempts=3)
        db.commit()
        job_id = job.id
        db.close()

        executor = _FlakyExecutor(fail_times=1)

        # Attempt 1 fails -> rescheduled with backoff
        assert run_worker_once(worker_id="w1", executor=executor, session_factory=factory) == 1
        assert executor.calls == 1

        db = factory()
        j1 = db.query(ActionExecution).filter(ActionExecution.id == job_id).first()
        p1 = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        assert j1 is not None and p1 is not None
        assert j1.status == "pending"
        assert j1.attempts == 1
        assert j1.last_error is not None and "Transient upstream error #1" in j1.last_error
        assert j1.next_attempt_at is not None
        assert p1.status == "approved"
        db.close()

        # Immediate poll before backoff elapses must NOT re-run early
        assert run_worker_once(worker_id="w1", executor=executor, session_factory=factory) == 0
        assert executor.calls == 1

        # Poll after backoff window elapses -> Attempt 2 succeeds
        future = utcnow() + timedelta(seconds=120)
        assert (
            run_worker_once(worker_id="w2", executor=executor, session_factory=factory, now=future)
            == 1
        )
        assert executor.calls == 2

        db = factory()
        j2 = db.query(ActionExecution).filter(ActionExecution.id == job_id).first()
        p2 = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        assert j2 is not None and p2 is not None
        assert j2.status == "executed"
        assert j2.attempts == 2
        assert j2.last_error is None
        assert p2.status == "executed"
        db.close()
    finally:
        eng.dispose()


def test_retry_exhaustion_marks_job_and_proposal_failed(tmp_path):
    factory, eng = _make_isolated_session_factory(tmp_path)
    try:
        db = factory()
        user_id, proposal_id = _seed_approved_proposal(db)
        job = enqueue_action_execution(db, proposal_id, approver_id=user_id, max_attempts=2)
        db.commit()
        job_id = job.id
        db.close()

        executor = _FlakyExecutor(fail_times=5)

        # Attempt 1 -> retry scheduled
        assert run_worker_once(worker_id="w1", executor=executor, session_factory=factory) == 1
        # Attempt 2 (after backoff) -> exhausted, permanently failed
        future = utcnow() + timedelta(seconds=120)
        assert (
            run_worker_once(worker_id="w1", executor=executor, session_factory=factory, now=future)
            == 1
        )
        assert executor.calls == 2

        db = factory()
        j = db.query(ActionExecution).filter(ActionExecution.id == job_id).first()
        p = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        audits = (
            db.query(AuditLog)
            .filter(AuditLog.resource_id == proposal_id, AuditLog.action == "execute")
            .all()
        )
        assert j is not None and p is not None
        assert j.status == "failed"
        assert j.attempts == 2
        assert j.completed_at is not None
        assert p.status == "failed"
        assert "Transient upstream error #2" in p.execution_result["error"]
        assert len(audits) == 1
        assert audits[0].details["status"] == "failed"
        db.close()
    finally:
        eng.dispose()


def test_stale_lock_recovery_requeues_or_fails_exhausted(tmp_path):
    factory, eng = _make_isolated_session_factory(tmp_path)
    try:
        db = factory()
        now = utcnow()
        stale_time = now - timedelta(seconds=600)
        fresh_time = now - timedelta(seconds=10)

        u1_id, p_retry_id = _seed_approved_proposal(db)
        u2_id, p_exhaust_id = _seed_approved_proposal(db)
        u3_id, p_fresh_id = _seed_approved_proposal(db)

        j_retry_id = str(uuid.uuid4())
        j_exhaust_id = str(uuid.uuid4())
        j_fresh_id = str(uuid.uuid4())

        j_retry = ActionExecution(
            id=j_retry_id,
            proposal_id=p_retry_id,
            idempotency_key=f"exec:{p_retry_id}",
            approver_id=u1_id,
            status="running",
            attempts=1,
            max_attempts=3,
            locked_at=stale_time,
            worker_id="crashed-worker-1",
        )
        j_exhaust = ActionExecution(
            id=j_exhaust_id,
            proposal_id=p_exhaust_id,
            idempotency_key=f"exec:{p_exhaust_id}",
            approver_id=u2_id,
            status="running",
            attempts=3,
            max_attempts=3,
            locked_at=stale_time,
            worker_id="crashed-worker-2",
        )
        j_fresh = ActionExecution(
            id=j_fresh_id,
            proposal_id=p_fresh_id,
            idempotency_key=f"exec:{p_fresh_id}",
            approver_id=u3_id,
            status="running",
            attempts=1,
            max_attempts=3,
            locked_at=fresh_time,
            worker_id="active-worker",
        )
        db.add_all([j_retry, j_exhaust, j_fresh])
        db.commit()

        reclaimed = reclaim_stale_executions(db, lock_timeout_sec=300.0, now=now)
        assert reclaimed == 2

        db.expire_all()
        assert (
            db.query(ActionExecution).filter(ActionExecution.id == j_retry_id).first().status
            == "pending"
        )
        assert (
            db.query(ActionExecution).filter(ActionExecution.id == j_exhaust_id).first().status
            == "failed"
        )
        assert (
            db.query(ActionProposal).filter(ActionProposal.id == p_exhaust_id).first().status
            == "failed"
        )
        assert (
            db.query(ActionExecution).filter(ActionExecution.id == j_fresh_id).first().status
            == "running"
        )
        db.close()
    finally:
        eng.dispose()


def test_rejected_proposal_never_executes_even_if_outbox_row_exists(tmp_path):
    factory, eng = _make_isolated_session_factory(tmp_path)
    try:
        db = factory()
        user_id, proposal_id = _seed_approved_proposal(db, status="rejected")
        job = enqueue_action_execution(db, proposal_id, approver_id=user_id, max_attempts=3)
        db.commit()
        job_id = job.id
        claimed = claim_execution_job(db, worker_id="w-guard", proposal_id=proposal_id)
        assert claimed is not None
        claimed_id = claimed.id
        db.close()

        executor = _FlakyExecutor(fail_times=0)
        outcome = process_execution_job(
            claimed_id, worker_id="w-guard", executor=executor, session_factory=factory
        )
        assert outcome == "skipped"
        assert executor.calls == 0

        db = factory()
        p = db.query(ActionProposal).filter(ActionProposal.id == proposal_id).first()
        j = db.query(ActionExecution).filter(ActionExecution.id == job_id).first()
        assert p is not None and j is not None
        assert p.status == "rejected"
        assert p.execution_result is None
        assert j.status == "failed"
        assert j.result["skipped"] is True
        db.close()
    finally:
        eng.dispose()


def test_concurrent_workers_claim_same_job_at_most_once(tmp_path):
    factory, eng = _make_isolated_session_factory(tmp_path)
    try:
        db = factory()
        user_id, proposal_id = _seed_approved_proposal(db)
        enqueue_action_execution(db, proposal_id, approver_id=user_id, max_attempts=3)
        db.commit()
        db.close()

        def try_claim(idx: int):
            s = factory()
            try:
                job = claim_execution_job(s, worker_id=f"worker-{idx}", proposal_id=proposal_id)
                return job.id if job is not None else None
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(try_claim, range(6)))

        winners = [r for r in results if r is not None]
        assert len(winners) == 1
    finally:
        eng.dispose()


def test_action_worker_loop_starts_and_stops_cleanly(tmp_path):
    factory, eng = _make_isolated_session_factory(tmp_path)
    try:
        loop = ActionWorkerLoop(poll_interval_sec=0.2, session_factory=factory)
        loop.start()
        loop.stop(timeout=2.0)
        assert loop._thread is None
    finally:
        eng.dispose()


def test_alembic_durable_action_executions_upgrade_and_downgrade(tmp_path):
    db_file = tmp_path / "alembic_phase5.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file}"

    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0, f"alembic upgrade head failed: {up.stderr}"

    eng = create_engine(f"sqlite:///{db_file}")
    try:
        cols = {c["name"] for c in inspect(eng).get_columns("action_executions")}
        for expected in (
            "approver_id",
            "attempts",
            "max_attempts",
            "next_attempt_at",
            "locked_at",
            "worker_id",
            "last_error",
            "updated_at",
            "completed_at",
        ):
            assert expected in cols
    finally:
        eng.dispose()

    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "-1"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
    )
    assert down.returncode == 0, f"alembic downgrade -1 failed: {down.stderr}"

    reup = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
    )
    assert reup.returncode == 0, f"alembic re-upgrade head failed: {reup.stderr}"
