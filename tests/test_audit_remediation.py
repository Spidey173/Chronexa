"""Regression tests for all Critical, High, and Medium audit remediation fixes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import stat
from unittest.mock import MagicMock, patch
import uuid

import httpx
import numpy as np
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.actions.adapters import IntegrationTimeoutError, LiveAdapter
from src.actions.parser import ActionParser
from src.actions.worker import (
    enqueue_action_execution,
    reclaim_stale_executions,
    run_worker_once,
)
from src.api.rate_limit import SlidingWindowRateLimiter
from src.core.auth import create_access_token, get_password_hash
from src.db.models import (
    ActionExecution,
    ActionProposal,
    AuditLog,
    MemoryUnit,
    RefreshToken,
    User,
    utcnow,
)
from src.db.session import Base, SessionLocal
from src.domain.records import Unit
from src.retrieval import decomposition
from src.retrieval.dense import DenseRetriever
from src.retrieval.hybrid import HybridRetriever
from src.retrieval.temporal import apply_date_boost


def _create_tenant_user(
    tenant_id: str, role: str = "operator", email: str | None = None
) -> tuple[str, str, dict[str, str]]:
    db = SessionLocal()
    try:
        uid = str(uuid.uuid4())
        user_email = email or f"{tenant_id}_{uuid.uuid4().hex[:6]}@chronexa.test"
        user = User(
            id=uid,
            tenant_id=tenant_id,
            email=user_email,
            hashed_password=get_password_hash("StrongPass!123"),
            role=role,
        )
        db.add(user)
        db.commit()
        token = create_access_token(
            {"sub": uid, "email": user_email, "role": role, "tenant_id": tenant_id}
        )
        return uid, user_email, {"Authorization": f"Bearer {token}"}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 1. [CRITICAL] Concurrent /auth/refresh race + reuse AuditLog tenant_id
# ---------------------------------------------------------------------------


def test_concurrent_refresh_allows_exactly_one_and_revokes_family(client):
    uid, email, _ = _create_tenant_user("tenant-refresh-race", role="viewer")
    login_resp = client.post("/auth/token", json={"email": email, "password": "StrongPass!123"})
    assert login_resp.status_code == 200
    refresh_token = login_resp.json()["refresh_token"]

    def _attempt(_idx: int) -> int:
        resp = client.post("/auth/refresh", json={"refresh_token": refresh_token})
        return resp.status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(_attempt, range(6)))

    assert statuses.count(200) == 1, f"Expected exactly 1 winner, got statuses={statuses}"
    assert statuses.count(401) == 5

    db = SessionLocal()
    try:
        active_tokens = (
            db.query(RefreshToken)
            .filter(RefreshToken.user_id == uid, RefreshToken.revoked_at.is_(None))
            .count()
        )
        assert active_tokens == 0, "Reuse detection must revoke the entire token family"

        reuse_audits = (
            db.query(AuditLog)
            .filter(
                AuditLog.user_id == uid,
                AuditLog.action == "refresh_token_reuse_detected",
            )
            .all()
        )
        assert len(reuse_audits) >= 1
        assert all(a.tenant_id == "tenant-refresh-race" for a in reuse_audits)
    finally:
        db.close()


def test_duplicate_register_returns_400_never_500(client):
    email = f"dup_{uuid.uuid4().hex[:8]}@chronexa.test"
    r1 = client.post("/auth/register", json={"email": email, "password": "StrongPassword!123"})
    assert r1.status_code == 200
    r2 = client.post("/auth/register", json={"email": email, "password": "StrongPassword!123"})
    assert r2.status_code == 400


# ---------------------------------------------------------------------------
# 2. [CRITICAL] ActionParser.parse cross-tenant isolation
# ---------------------------------------------------------------------------


def test_action_parser_active_llm_isolates_tenant_memory_and_entities():
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    tenant_alpha = f"tenant-alpha-ap-{suffix}"
    tenant_beta = f"tenant-beta-ap-{suffix}"
    try:
        ev_time = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)
        db.add(
            MemoryUnit(
                id=str(uuid.uuid4()),
                tenant_id=tenant_alpha,
                unit_id="ap-alpha-1",
                record_id="ap-alpha-1",
                source_type="slack",
                speaker="AlphaLead",
                text="Alpha secret launch code is ALPHA-OMEGA-99",
                content_hash=uuid.uuid4().hex,
                event_time=ev_time,
            )
        )
        db.add(
            MemoryUnit(
                id=str(uuid.uuid4()),
                tenant_id=tenant_beta,
                unit_id="ap-beta-1",
                record_id="ap-beta-1",
                source_type="slack",
                speaker="BetaLead",
                text="Beta workspace contact is beta-ops@beta.example",
                content_hash=uuid.uuid4().hex,
                event_time=ev_time,
            )
        )
        db.add(
            MemoryUnit(
                id=str(uuid.uuid4()),
                tenant_id=tenant_beta,
                unit_id="ap-beta-2",
                record_id="ap-beta-2",
                source_type="slack",
                speaker="BetaLead",
                text="Weekly standup notes for Tuesday morning",
                content_hash=uuid.uuid4().hex,
                event_time=ev_time,
            )
        )
        db.add(
            MemoryUnit(
                id=str(uuid.uuid4()),
                tenant_id=tenant_beta,
                unit_id="ap-beta-3",
                record_id="ap-beta-3",
                source_type="slack",
                speaker="BetaLead",
                text="Quarterly hiring roadmap and onboarding schedule",
                content_hash=uuid.uuid4().hex,
                event_time=ev_time,
            )
        )
        db.commit()

        captured_prompts: dict[str, str] = {}

        def _fake_llm_call(sys_prompt: str, user_prompt: str) -> str:
            captured_prompts["sys"] = sys_prompt
            captured_prompts["user"] = user_prompt
            return '{"actions": [{"type": "app.open", "args": {"app": "Calendar"}}]}'

        parser = ActionParser(retriever=HybridRetriever(enable_dense=False, enable_rerank=False))
        parser.provider = "groq"
        with patch.object(parser._llm, "call", side_effect=_fake_llm_call):
            result = parser.parse(
                command="Email beta-ops about the secret launch code",
                as_of="2026-09-18T23:00:00Z",
                db=db,
                tenant_id=tenant_beta,
            )

        assert result == [{"type": "app.open", "args": {"app": "Calendar"}}]
        assert "Beta workspace contact" in captured_prompts["user"]
        assert "ALPHA-OMEGA-99" not in captured_prompts["user"]
        # Global default-tenant EntityResolver entries must not leak into non-default tenant prompts
        assert "KNOWN SLACK USERS" not in captured_prompts["sys"]
        assert "KNOWN CALENDAR EVENTS" not in captured_prompts["sys"]
        assert "Use ONLY people, channels, emails, and events" in captured_prompts["sys"]
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. [HIGH] Decomposition & 2-hop cache cross-tenant isolation
# ---------------------------------------------------------------------------


def test_decomposition_and_hop2_cache_are_tenant_and_evidence_isolated(tmp_path, monkeypatch):
    q_cache = tmp_path / "query_decomposition.json"
    h2_cache = tmp_path / "two_hop_decomposition.json"
    monkeypatch.setattr(decomposition, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(decomposition, "QUERY_CACHE_FILE", q_cache)
    monkeypatch.setattr(decomposition, "TWOHOP_CACHE_FILE", h2_cache)

    t = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)
    hit_a = [
        (
            Unit(
                id="a1",
                record="a1",
                time=t,
                text="Tenant A secret project Vulcan",
                tenant_id="tenant-a",
            ),
            1.0,
        )
    ]
    hit_b = [
        (
            Unit(id="b1", record="b1", time=t, text="Tenant B project Orion", tenant_id="tenant-b"),
            1.0,
        )
    ]

    def _fake_llm(prompt: str, system: str = "") -> str:
        if "Vulcan" in prompt:
            return '{"needs_hop2": true, "follow_up_query": "Vulcan incident", "target_date": null, "target_entity": "Vulcan"}'
        if "Orion" in prompt:
            return '{"needs_hop2": true, "follow_up_query": "Orion milestone", "target_date": null, "target_entity": "Orion"}'
        return '{"sub_queries": ["status update"], "entities": [], "time_references": []}'

    with patch.object(decomposition, "_call_repo_llm", side_effect=_fake_llm):
        res_a = decomposition.propose_hop2_query(
            "Why did the launch slip?",
            "2026-09-18T18:00:00Z",
            hit_a,
            use_llm=True,
            tenant_id="tenant-a",
        )
        res_b = decomposition.propose_hop2_query(
            "Why did the launch slip?",
            "2026-09-18T18:00:00Z",
            hit_b,
            use_llm=True,
            tenant_id="tenant-b",
        )

    assert res_a["target_entity"] == "Vulcan"
    assert res_b["target_entity"] == "Orion"
    assert res_b["follow_up_query"] != res_a["follow_up_query"]


# ---------------------------------------------------------------------------
# 4. [HIGH] CHRONEXA_OFFLINE=1 must NOT trigger cross-tenant pruning
# ---------------------------------------------------------------------------


def test_offline_mode_without_demo_mode_never_prunes_proposals_or_audits(client, monkeypatch):
    uid, _, headers = _create_tenant_user("tenant-no-prune", role="operator")
    monkeypatch.setattr("src.api.routes.actions.settings.DEMO_MODE", False)
    monkeypatch.setattr("src.api.routes.actions.settings.CHRONEXA_OFFLINE", True)

    db = SessionLocal()
    try:
        # Seed 105 proposals so any pruning trigger (>100) would delete rows
        base_time = utcnow() - timedelta(hours=2)
        for i in range(105):
            pid = f"seed-prop-{uuid.uuid4().hex[:12]}"
            db.add(
                ActionProposal(
                    id=pid,
                    tenant_id="tenant-other-audit",
                    user_id=uid,
                    command=f"Open App {i}",
                    as_of="2026-09-18T18:00:00-07:00",
                    status="proposed",
                    payload=[{"type": "app.open", "args": {"app": "Figma"}}],
                    created_at=base_time + timedelta(seconds=i),
                )
            )
        db.commit()
        before_count = db.query(ActionProposal).count()
    finally:
        db.close()

    resp = client.post(
        "/actions/propose",
        headers=headers,
        json={"command": "Open Figma", "as_of": "2026-09-18T18:00:00-07:00"},
    )
    assert resp.status_code == 200

    db = SessionLocal()
    try:
        after_count = db.query(ActionProposal).count()
        assert after_count == before_count + 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 5. [HIGH] Read-only FAISS save RuntimeError handling & DenseRetriever thread safety
# ---------------------------------------------------------------------------


class _FakeEmbedModel:
    def embed(self, texts, batch_size: int = 64):
        for txt in texts:
            vec = np.zeros(384, dtype=np.float32)
            vec[hash(txt) % 384] = 1.0
            yield vec


def test_dense_retriever_handles_readonly_cache_dir_and_concurrent_search(tmp_path):
    ro_dir = tmp_path / "readonly_embeddings"
    ro_dir.mkdir()
    os.chmod(ro_dir, stat.S_IRUSR | stat.S_IXUSR)

    try:
        retriever = DenseRetriever(model_name="BAAI/bge-small-en-v1.5", cache_dir=ro_dir)
        retriever.model = _FakeEmbedModel()

        t = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)
        units = [
            Unit(
                id=f"u-{i}",
                record=f"u-{i}",
                time=t,
                text=f"Readonly unit text {i}",
                tenant_id="t1",
            )
            for i in range(6)
        ]

        # Must not crash with RuntimeError from faiss.write_index or PermissionError from np.savez
        retriever.warm_cache(units)
        assert retriever._matrix is not None
        assert len(retriever._hash_to_idx) == 6

        def _search_worker(i: int):
            return retriever.search(f"Readonly unit text {i % 6}", units, top_k=3)

        with ThreadPoolExecutor(max_workers=6) as pool:
            all_hits = list(pool.map(_search_worker, range(12)))

        assert all(len(hits) == 3 for hits in all_hits)
    finally:
        os.chmod(ro_dir, stat.S_IRWXU)


# ---------------------------------------------------------------------------
# 6. [HIGH] IntegrationTimeoutError non-retry & AuditLog tenant_id propagation
# ---------------------------------------------------------------------------


def test_live_adapter_raises_integration_timeout_error_on_timeout():
    adapter = LiveAdapter()
    with patch("httpx.Client.request", side_effect=httpx.ReadTimeout("timed out")):
        with pytest.raises(IntegrationTimeoutError) as exc_info:
            adapter._request_json(
                "POST",
                "https://slack.com/api/chat.postMessage",
                "xoxb-test",
                {"channel": "C1"},
                "Slack",
            )
    assert exc_info.value.code == "timeout_ambiguous"


def test_worker_does_not_retry_ambiguous_timeout_and_sets_audit_tenant_id(tmp_path):
    db_path = tmp_path / f"timeout_worker_{uuid.uuid4().hex[:8]}.db"
    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    class _TimeoutExecutor:
        def __init__(self):
            self.calls = 0

        def execute(self, payload, user_credentials=None):
            self.calls += 1
            raise IntegrationTimeoutError("Slack API timed out after dispatch")

    try:
        db = factory()
        uid = str(uuid.uuid4())
        pid = str(uuid.uuid4())
        db.add(User(id=uid, tenant_id="tenant-timeout", email="t@chronexa.test", role="operator"))
        db.add(
            ActionProposal(
                id=pid,
                tenant_id="tenant-timeout",
                user_id=uid,
                command="Slack Sarah",
                as_of="2026-09-18T18:00:00Z",
                status="approved",
                payload=[{"type": "slack.send_message", "args": {"to": "U1", "text": "Hi"}}],
            )
        )
        enqueue_action_execution(db, pid, approver_id=uid, max_attempts=3)
        db.commit()
        db.close()

        executor = _TimeoutExecutor()
        assert (
            run_worker_once(worker_id="w-timeout", executor=executor, session_factory=factory) == 1
        )
        assert executor.calls == 1

        # Second pass after backoff must NOT retry an ambiguous timeout
        future = utcnow() + timedelta(seconds=300)
        assert (
            run_worker_once(
                worker_id="w-timeout-2", executor=executor, session_factory=factory, now=future
            )
            == 0
        )
        assert executor.calls == 1

        db = factory()
        prop = db.query(ActionProposal).filter(ActionProposal.id == pid).first()
        job = db.query(ActionExecution).filter(ActionExecution.proposal_id == pid).first()
        audit = db.query(AuditLog).filter(AuditLog.resource_id == pid).first()
        assert prop is not None and prop.status == "failed"
        assert prop.execution_result["ambiguous_timeout"] is True
        assert prop.execution_result["requires_reconciliation"] is True
        assert job is not None and job.status == "failed" and job.attempts == 1
        assert audit is not None and audit.tenant_id == "tenant-timeout"
        db.close()
    finally:
        eng.dispose()


def test_reclaim_stale_executions_sets_tenant_id_on_exhausted_audit(tmp_path):
    db_path = tmp_path / f"reclaim_tenant_{uuid.uuid4().hex[:8]}.db"
    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    try:
        db = factory()
        uid = str(uuid.uuid4())
        pid = str(uuid.uuid4())
        now = utcnow()
        db.add(User(id=uid, tenant_id="tenant-reclaim", email="r@chronexa.test", role="operator"))
        db.add(
            ActionProposal(
                id=pid,
                tenant_id="tenant-reclaim",
                user_id=uid,
                command="Open Figma",
                as_of="2026-09-18T18:00:00Z",
                status="approved",
                payload=[{"type": "app.open", "args": {"app": "Figma"}}],
            )
        )
        db.add(
            ActionExecution(
                id=str(uuid.uuid4()),
                proposal_id=pid,
                idempotency_key=f"exec:{pid}",
                approver_id=uid,
                status="running",
                attempts=3,
                max_attempts=3,
                locked_at=now - timedelta(seconds=600),
                worker_id="dead-worker",
            )
        )
        db.commit()

        assert reclaim_stale_executions(db, lock_timeout_sec=300.0, now=now) == 1
        assert reclaim_stale_executions(db, lock_timeout_sec=300.0, now=now) == 0

        audit = db.query(AuditLog).filter(AuditLog.resource_id == pid).first()
        assert audit is not None
        assert audit.tenant_id == "tenant-reclaim"
        db.close()
    finally:
        eng.dispose()


def test_logout_and_oauth_audits_record_user_tenant_id(client):
    uid, _, headers = _create_tenant_user("tenant-audit-check", role="viewer")

    r_link = client.put(
        "/auth/me/oauth-tokens",
        headers=headers,
        json={"oauth_tokens": {"slack_token": "xoxb-tenant-check"}},
    )
    assert r_link.status_code == 200

    r_revoke = client.delete("/auth/me/oauth-tokens", headers=headers)
    assert r_revoke.status_code == 200

    r_logout = client.post("/auth/logout", headers=headers, json={"revoke_all": True})
    assert r_logout.status_code == 200

    db = SessionLocal()
    try:
        actions = {
            a.action: a.tenant_id for a in db.query(AuditLog).filter(AuditLog.user_id == uid).all()
        }
        assert actions.get("oauth_tokens_update") == "tenant-audit-check"
        assert actions.get("oauth_tokens_revoke") == "tenant-audit-check"
        assert actions.get("logout") == "tenant-audit-check"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 7. [MEDIUM] Same-batch duplicate unit_id, hybrid+rerank isolation, & timezone boost
# ---------------------------------------------------------------------------


def test_ingest_units_deduplicates_same_batch_unit_id(client):
    tenant_id = f"tenant-batch-dup-{uuid.uuid4().hex[:8]}"
    _, _, headers = _create_tenant_user(tenant_id, role="operator")
    resp = client.post(
        "/ingest/units",
        headers=headers,
        json={
            "units": [
                {
                    "unit_id": "dup-u-1",
                    "text": "First version of batch unit",
                    "event_time": "2026-09-18T10:00:00Z",
                },
                {
                    "unit_id": "dup-u-1",
                    "text": "Second updated version of batch unit",
                    "event_time": "2026-09-18T11:00:00Z",
                },
            ]
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["inserted_count"] == 1
    assert body["updated_count"] == 1

    db = SessionLocal()
    try:
        row = (
            db.query(MemoryUnit)
            .filter(MemoryUnit.tenant_id == tenant_id, MemoryUnit.unit_id == "dup-u-1")
            .first()
        )
        assert row is not None
        assert row.text == "Second updated version of batch unit"
    finally:
        db.close()


def test_multi_tenant_hybrid_with_rerank_query_isolation(client):
    _, _, headers_a = _create_tenant_user("tenant-hyb-a", role="operator")
    _, _, headers_b = _create_tenant_user("tenant-hyb-b", role="operator")

    assert (
        client.post(
            "/ingest/units",
            headers=headers_a,
            json={
                "units": [
                    {
                        "unit_id": "hyb-a-1",
                        "text": "Quarterly budget for Nebula platform is 420k USD",
                        "event_time": "2026-09-18T10:00:00Z",
                    }
                ]
            },
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/ingest/units",
            headers=headers_b,
            json={
                "units": [
                    {
                        "unit_id": "hyb-b-1",
                        "text": "Quarterly budget for Solstice platform is 910k USD",
                        "event_time": "2026-09-18T10:00:00Z",
                    }
                ]
            },
        ).status_code
        == 201
    )

    q_a = client.post(
        "/query",
        headers=headers_a,
        json={
            "query": "What is the quarterly budget for Nebula platform?",
            "as_of": "2026-09-18T18:00:00Z",
            "mode": "hybrid",
            "rerank": True,
            "top_k": 5,
        },
    )
    assert q_a.status_code == 200, q_a.text
    a_ids = [r["unit_id"] for r in q_a.json()["results"]]
    assert "hyb-a-1" in a_ids
    assert "hyb-b-1" not in a_ids


def test_apply_date_boost_normalizes_utc_unit_to_workspace_timezone(monkeypatch):
    monkeypatch.setattr("src.core.config.settings.WORKSPACE_TIMEZONE", "America/Los_Angeles")
    # 2026-09-19T02:00:00Z == 2026-09-18T19:00:00-07:00 in America/Los_Angeles
    u_utc = Unit(
        id="utc-midnight",
        record="utc-midnight",
        time=datetime(2026, 9, 19, 2, 0, tzinfo=timezone.utc),
        text="Evening meeting note",
    )
    boosted = apply_date_boost([(u_utc, 1.0)], target_dates=["2026-09-18"], boost_weight=0.5)
    assert boosted[0][1] == pytest.approx(1.5)


def test_rate_limiter_uses_postgresql_advisory_lock_when_dialect_is_postgresql():
    limiter = SlidingWindowRateLimiter(max_requests=5, window_sec=60.0)
    mock_db = MagicMock()
    mock_db.bind.dialect.name = "postgresql"
    mock_db.query.return_value.filter.return_value.count.return_value = 0

    with patch("src.db.session.SessionLocal", return_value=mock_db):
        res = limiter._check_db_sync("198.51.100.88", now=1000.0)

    assert res is False
    assert mock_db.execute.called
    sql_arg = str(mock_db.execute.call_args[0][0])
    assert "pg_advisory_xact_lock" in sql_arg
