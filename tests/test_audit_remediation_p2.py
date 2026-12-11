"""Pass-2 regression tests for audit remediation fixes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from unittest.mock import patch
import uuid

from fastapi import HTTPException
import numpy as np
import pytest

from src.actions.parser import ActionParser, ActionValidationError
from src.api.routes.common import require_demo_or_401
from src.core.config import DATA_DIR, Settings, validate_production_security
from src.db.models import ActionExecution, ActionProposal, AuditLog, MemoryUnit, User, utcnow
from src.db.session import SessionLocal
from src.domain.records import Unit, load as load_seed_units
from src.ingestion.loader import get_tenant_visible_units
from src.retrieval import bm25, decomposition
from src.retrieval.dense import DenseRetriever
from src.retrieval.hybrid import HybridRetriever
from tests.test_audit_remediation import _create_tenant_user


def test_action_parser_offline_and_llm_fallback_isolate_tenant_entities():
    parser = ActionParser(retriever=HybridRetriever(enable_dense=False, enable_rerank=False))
    as_of = "2026-09-18T18:00:00Z"

    parser.provider = "none"
    with pytest.raises(ActionValidationError):
        parser.parse("Email Sarah about the proposal", as_of=as_of, tenant_id="tenant-beta")

    with pytest.raises(ActionValidationError):
        parser.parse("Slack Sarah about the launch", as_of=as_of, tenant_id="tenant-beta")

    with pytest.raises(ActionValidationError):
        parser.parse("Reschedule my 1:1 with Sarah", as_of=as_of, tenant_id="tenant-beta")

    parser.provider = "groq"
    with patch.object(parser._llm, "call", side_effect=RuntimeError("LLM unavailable")):
        fallback_actions = parser.parse(
            "Email Sarah about the proposal", as_of=as_of, tenant_id="tenant-beta"
        )
    assert len(fallback_actions) == 1
    assert fallback_actions[0]["type"] == "clarify"
    default_email = parser.entities.resolve_email("Sarah Kim") or ""
    assert default_email and default_email not in json.dumps(fallback_actions)

    parser.provider = "none"
    default_actions = parser.parse(
        "Email Sarah Kim about the proposal", as_of=as_of, tenant_id="default"
    )
    assert default_actions[0]["type"] == "gmail.send"
    assert default_actions[0]["args"]["to"] == [default_email]


def test_decomposition_cache_concurrent_writes_are_atomic_and_corruption_free(
    tmp_path, monkeypatch
):
    q_cache = tmp_path / "query_decomposition.json"
    h2_cache = tmp_path / "two_hop_decomposition.json"
    monkeypatch.setattr(decomposition, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(decomposition, "QUERY_CACHE_FILE", q_cache)
    monkeypatch.setattr(decomposition, "TWOHOP_CACHE_FILE", h2_cache)

    t = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)

    def _fake_llm(prompt: str, system: str = "") -> str:
        if "hop2" in system.lower() or "follow_up_query" in prompt or "evidence" in prompt.lower():
            return json.dumps(
                {
                    "needs_hop2": True,
                    "follow_up_query": f"followup-{uuid.uuid4().hex[:6]}",
                    "target_date": None,
                    "target_entity": "Chronexa",
                }
            )
        return json.dumps(
            {
                "sub_queries": [f"subq-{uuid.uuid4().hex[:6]}"],
                "entities": ["Chronexa"],
                "time_references": [],
            }
        )

    def _worker(idx: int) -> None:
        tenant = f"tenant-{idx % 4}"
        query = f"What happened in incident {idx}?"
        hits = [
            (
                Unit(
                    id=f"u-{idx}",
                    record=f"u-{idx}",
                    time=t,
                    text=f"Incident {idx} note for {tenant}",
                    tenant_id=tenant,
                ),
                1.0,
            )
        ]
        decomposition.decompose_query(query, "2026-09-18T18:00:00Z", use_llm=True, tenant_id=tenant)
        decomposition.propose_hop2_query(
            query, "2026-09-18T18:00:00Z", hits, use_llm=True, tenant_id=tenant
        )

    with patch.object(decomposition, "_call_repo_llm", side_effect=_fake_llm):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_worker, range(24)))

    q_data = json.loads(q_cache.read_text(encoding="utf-8"))
    h2_data = json.loads(h2_cache.read_text(encoding="utf-8"))
    assert len(q_data) == 24
    assert len(h2_data) == 24


def test_production_blocks_demo_mode_on_startup_and_routes(monkeypatch):
    prod_settings = Settings(ENVIRONMENT="production", DEMO_MODE=True)
    with pytest.raises(RuntimeError, match="DEMO_MODE"):
        validate_production_security(prod_settings)

    monkeypatch.setattr("src.api.routes.common.settings.ENVIRONMENT", "production")
    monkeypatch.setattr("src.api.routes.common.settings.DEMO_MODE", True)
    with pytest.raises(HTTPException) as exc_info:
        require_demo_or_401(None, "/api/search")
    assert exc_info.value.status_code == 401


def test_approve_action_respects_action_worker_disabled(client, monkeypatch):
    uid, _, headers = _create_tenant_user("tenant-worker-disabled", role="operator")
    monkeypatch.setattr("src.api.routes.actions.settings.ACTION_WORKER_ENABLED", False)

    propose = client.post(
        "/actions/propose",
        headers=headers,
        json={"command": "Open Figma", "as_of": "2026-09-18T18:00:00Z"},
    )
    assert propose.status_code == 200
    proposal_id = propose.json()["id"]

    approve = client.post(f"/actions/{proposal_id}/approve", headers=headers)
    assert approve.status_code == 200

    db = SessionLocal()
    try:
        job = db.query(ActionExecution).filter(ActionExecution.proposal_id == proposal_id).first()
        assert job is not None
        assert job.status == "pending"
        assert job.attempts == 0
    finally:
        db.query(ActionExecution).filter(ActionExecution.proposal_id == proposal_id).delete()
        db.query(AuditLog).filter(AuditLog.resource_id == proposal_id).delete()
        db.query(ActionProposal).filter(ActionProposal.id == proposal_id).delete()
        db.query(User).filter(User.id == uid).delete()
        db.commit()
        db.close()


class _FakeEmbedModel:
    def embed(self, texts, batch_size: int = 64):
        for txt in texts:
            vec = np.zeros(384, dtype=np.float32)
            vec[hash(txt) % 384] = 1.0
            yield vec


def test_dense_retriever_search_does_not_persist_queries_to_vector_store(tmp_path):
    retriever = DenseRetriever(model_name="BAAI/bge-small-en-v1.5", cache_dir=tmp_path)
    retriever.model = _FakeEmbedModel()

    t = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)
    units = [
        Unit(id=f"d-{i}", record=f"d-{i}", time=t, text=f"Document unit {i}", tenant_id="t1")
        for i in range(4)
    ]
    retriever.warm_cache(units)
    initial_count = retriever.vector_store.count()

    with patch.object(retriever.vector_store, "save") as mock_save:
        for i in range(5):
            hits = retriever.search(f"unseen search query {i}", units, top_k=2)
            assert len(hits) == 2

    assert retriever.vector_store.count() == initial_count
    assert mock_save.call_count == 0


def test_fallback_parser_and_bm25_normalize_utc_timestamps_to_workspace_tz(monkeypatch):
    monkeypatch.setattr("src.core.config.settings.WORKSPACE_TIMEZONE", "America/Los_Angeles")
    utc_dt = datetime(2026, 9, 19, 2, 0, tzinfo=timezone.utc)
    unit = Unit(id="tz-u-1", record="tz-u-1", time=utc_dt, text="Late evening sync")
    _title_tokens, body_tokens = bm25.tokenize_passage(unit)
    assert "18" in body_tokens
    assert "09" in body_tokens

    parser = ActionParser(retriever=HybridRetriever(enable_dense=False, enable_rerank=False))
    parser.provider = "none"
    actions = parser.parse(
        "Remind me today at 8pm to review the deck",
        as_of="2026-09-19T02:00:00Z",
        tenant_id="default",
    )
    assert actions[0]["type"] == "reminder.create"
    assert actions[0]["args"]["due"] == "2026-09-18T20:00:00-07:00"

    # Across DST fallback (2026-11-01 in America/Los_Angeles): PDT (-07:00) as_of -> PST (-08:00) event
    parser.entities.events.append(
        {
            "id": "cal-dst-test",
            "summary": "Winter Planning Review",
            "start": {"dateTime": "2026-11-02T10:00:00-08:00"},
            "end": {"dateTime": "2026-11-02T11:00:00-08:00"},
        }
    )
    try:
        dst_actions = parser.parse(
            "Remind me an hour before the Winter Planning Review to check slides",
            as_of="2026-10-31T18:00:00-07:00",
            tenant_id="default",
        )
        assert dst_actions[0]["type"] == "reminder.create"
        assert dst_actions[0]["args"]["due"] == "2026-11-02T09:00:00-08:00"
    finally:
        parser.entities.events.pop()


def test_default_tenant_soft_deleted_override_masks_seed_unit():
    seed_units, *_ = load_seed_units(DATA_DIR)
    assert seed_units, "Expected non-empty filesystem seed corpus"
    target = seed_units[0]
    row_id = str(uuid.uuid4())

    db = SessionLocal()
    try:
        db.add(
            MemoryUnit(
                id=row_id,
                tenant_id="default",
                unit_id=target.id,
                record_id=target.record,
                source_type=target.source_type or "slack",
                speaker=target.speaker,
                text="Deleted override",
                content_hash=uuid.uuid4().hex,
                event_time=target.time,
                deleted_at=utcnow(),
            )
        )
        db.commit()

        visible_units = get_tenant_visible_units(
            as_of="2099-01-01T00:00:00Z", db=db, tenant_id="default"
        )
        visible_ids = {u.id for u in visible_units}
        assert target.id not in visible_ids
    finally:
        db.query(MemoryUnit).filter(MemoryUnit.id == row_id).delete()
        db.commit()
        db.close()
