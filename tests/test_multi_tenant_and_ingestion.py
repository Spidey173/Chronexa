"""Tests for Phase 8: multi-tenant isolation, incremental ingestion, and embeddings cache."""

import hashlib
import sqlite3
import uuid
from pathlib import Path

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from src.core.auth import create_access_token, get_password_hash
from src.core.config import ROOT_DIR, resolve_embeddings_cache_dir
from src.db.models import Tenant, User
from src.db.session import SessionLocal
from src.retrieval.dense import DenseRetriever


def _make_user_headers(tenant_id: str, role: str = "operator") -> tuple[str, dict[str, str]]:
    db = SessionLocal()
    try:
        if not db.query(Tenant).filter(Tenant.id == tenant_id).first():
            db.add(Tenant(id=tenant_id, slug=tenant_id, name=f"Tenant {tenant_id}"))
            db.flush()
        user = User(
            id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            email=f"mt_{tenant_id}_{uuid.uuid4().hex[:6]}@chronexa.test",
            hashed_password=get_password_hash("testpass123"),
            role=role,
        )
        db.add(user)
        db.commit()
        user_id = user.id
        token = create_access_token(
            {
                "sub": user.id,
                "email": user.email,
                "role": user.role,
                "tenant_id": user.tenant_id,
            }
        )
        return user_id, {"Authorization": f"Bearer {token}"}
    finally:
        db.close()


def test_resolve_embeddings_cache_dir_override(monkeypatch, tmp_path):
    custom = tmp_path / "emb_cache"
    monkeypatch.setenv("EMBEDDINGS_CACHE_DIR", str(custom))
    assert resolve_embeddings_cache_dir() == custom.resolve()


def test_dense_retriever_text_hash_namespacing(tmp_path):
    retriever = DenseRetriever(cache_dir=tmp_path)
    text = "Q4 launch plan"
    default_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert retriever._text_hash(text, "default") == default_hash
    assert retriever._text_hash(text, "tenant-a") != default_hash
    assert retriever._text_hash(text, "tenant-a") != retriever._text_hash(text, "tenant-b")


def test_incremental_ingestion_and_multi_tenant_search_isolation(client):
    suffix = uuid.uuid4().hex[:6]
    tenant_alpha = f"tenant-alpha-{suffix}"
    tenant_beta = f"tenant-beta-{suffix}"
    unit_id = f"u-alpha-{suffix}"
    record_id = f"rec-alpha-{suffix}"

    _, viewer_headers = _make_user_headers(tenant_alpha, role="viewer")
    _, alpha_headers = _make_user_headers(tenant_alpha, role="operator")
    _, beta_headers = _make_user_headers(tenant_beta, role="operator")

    # Viewer cannot ingest
    res_forbidden = client.post(
        "/ingest/units",
        json={
            "units": [
                {
                    "unit_id": unit_id,
                    "text": "Alpha secret project codename Zephyr launches on Oct 12.",
                    "event_time": "2026-09-10T10:00:00-07:00",
                }
            ]
        },
        headers=viewer_headers,
    )
    assert res_forbidden.status_code == 403

    # Operator ingests into tenant_alpha
    res_ingest = client.post(
        "/ingest/units",
        json={
            "units": [
                {
                    "unit_id": unit_id,
                    "record_id": record_id,
                    "text": "Alpha secret project codename Zephyr launches on Oct 12.",
                    "event_time": "2026-09-10T10:00:00-07:00",
                    "speaker": "Alice",
                }
            ]
        },
        headers=alpha_headers,
    )
    assert res_ingest.status_code == 201
    job_body = res_ingest.json()
    assert job_body["tenant_id"] == tenant_alpha
    assert job_body["inserted_count"] == 1
    job_id = job_body["job_id"]

    # Same tenant can view job; cross-tenant gets 404
    assert client.get(f"/ingest/jobs/{job_id}", headers=alpha_headers).status_code == 200
    assert client.get(f"/ingest/jobs/{job_id}", headers=beta_headers).status_code == 404

    # Temporal gating: before event_time (Sep 9), unit is NOT visible
    res_before = client.post(
        "/query",
        json={
            "query": "Zephyr",
            "as_of": "2026-09-09T10:00:00-07:00",
            "mode": "bm25",
            "top_k": 5,
        },
        headers=alpha_headers,
    )
    assert res_before.status_code == 200
    assert res_before.json()["count"] == 0

    # After event_time (Sep 11), unit IS visible to tenant_alpha
    res_after = client.post(
        "/query",
        json={
            "query": "Zephyr",
            "as_of": "2026-09-11T10:00:00-07:00",
            "mode": "bm25",
            "top_k": 5,
        },
        headers=alpha_headers,
    )
    assert res_after.status_code == 200
    assert res_after.json()["count"] == 1
    assert res_after.json()["results"][0]["id"] == unit_id

    # Tenant-beta CANNOT see tenant_alpha's unit or default seed corpus
    res_beta = client.post(
        "/query",
        json={
            "query": "Zephyr",
            "as_of": "2026-09-18T18:00:00-07:00",
            "mode": "bm25",
            "top_k": 5,
        },
        headers=beta_headers,
    )
    assert res_beta.status_code == 200
    assert res_beta.json()["count"] == 0

    # Cross-tenant patch/delete return 404
    assert (
        client.patch(
            f"/ingest/units/{unit_id}",
            json={"text": "Tampered"},
            headers=beta_headers,
        ).status_code
        == 404
    )
    assert client.delete(f"/ingest/units/{unit_id}", headers=beta_headers).status_code == 404

    # Same-tenant patch updates text
    res_patch = client.patch(
        f"/ingest/units/{unit_id}",
        json={"text": "Alpha secret project codename Zephyr2 launches on Oct 15."},
        headers=alpha_headers,
    )
    assert res_patch.status_code == 200
    res_after_patch = client.post(
        "/query",
        json={
            "query": "Zephyr2",
            "as_of": "2026-09-18T18:00:00-07:00",
            "mode": "bm25",
            "top_k": 5,
        },
        headers=alpha_headers,
    )
    assert res_after_patch.status_code == 200
    assert res_after_patch.json()["count"] == 1

    # Same-tenant soft-delete hides unit at/after deleted_at, keeps visible before deleted_at
    res_del = client.delete(
        f"/ingest/units/{unit_id}?deleted_at=2026-09-15T12:00:00-07:00",
        headers=alpha_headers,
    )
    assert res_del.status_code == 200

    res_pre_del = client.post(
        "/query",
        json={
            "query": "Zephyr2",
            "as_of": "2026-09-14T12:00:00-07:00",
            "mode": "bm25",
            "top_k": 5,
        },
        headers=alpha_headers,
    )
    assert res_pre_del.json()["count"] == 1

    res_post_del = client.post(
        "/query",
        json={
            "query": "Zephyr2",
            "as_of": "2026-09-16T12:00:00-07:00",
            "mode": "bm25",
            "top_k": 5,
        },
        headers=alpha_headers,
    )
    assert res_post_del.json()["count"] == 0


def test_multi_tenant_action_proposal_isolation(client):
    _, alpha_headers = _make_user_headers("tenant-act-a", role="operator")
    _, beta_headers = _make_user_headers("tenant-act-b", role="operator")

    res_prop = client.post(
        "/actions/propose",
        json={"command": "Open Figma", "as_of": "2026-09-18T18:00:00-07:00"},
        headers=alpha_headers,
    )
    assert res_prop.status_code == 200
    prop_id = res_prop.json()["id"]

    # Cross-tenant get/approve/reject must all return 404
    assert client.get(f"/actions/{prop_id}", headers=beta_headers).status_code == 404
    assert client.post(f"/actions/{prop_id}/approve", headers=beta_headers).status_code == 404
    assert client.post(f"/actions/{prop_id}/reject", headers=beta_headers).status_code == 404

    # Same-tenant get succeeds
    assert client.get(f"/actions/{prop_id}", headers=alpha_headers).status_code == 200


def test_alembic_e5f1a3c8b9d0_seeds_default_tenant(tmp_path: Path):
    db_file = tmp_path / "mt_alembic.db"
    alembic_cfg = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    alembic_command.upgrade(alembic_cfg, "head")
    conn = sqlite3.connect(str(db_file))
    try:
        row = conn.execute("SELECT id, slug FROM tenants WHERE id = 'default'").fetchone()
        assert row == ("default", "default")
    finally:
        conn.close()
